import os
import re
import json
import tempfile
import uuid
import zipfile
import io
import base64
import hashlib
import posixpath
import html as html_lib
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
import streamlit as st

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
st.set_page_config(
    page_title="Forge AI",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)

AI_ENDPOINT  = "https://raujzsawwpmixwlcgcgs.supabase.co/functions/v1/public-ai-api"
AI_KEY       = os.getenv("COMPLEX_AI_KEY", "")
PERSIST_FILE = Path(tempfile.gettempdir()) / "forge_projects.json"


# ─────────────────────────────────────────────
# PERSISTENCE  (JSON file — survives reruns, lost on container restart)
# ─────────────────────────────────────────────
def _load_persisted() -> dict:
    try:
        if PERSIST_FILE.exists():
            return json.loads(PERSIST_FILE.read_text())
    except Exception:
        pass
    return {}


def persist_projects():
    """Save all projects to disk (excludes non-serialisable vfs_root path)."""
    try:
        safe = {}
        for pid, p in st.session_state["projects"].items():
            safe[pid] = {k: v for k, v in p.items() if k != "vfs_root"}
        PERSIST_FILE.write_text(json.dumps(safe, ensure_ascii=False))
    except Exception:
        pass


# ─────────────────────────────────────────────
# URL SCRAPER
# ─────────────────────────────────────────────
SCRAPE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}


def scrape_url(url: str, timeout: int = 15) -> dict:
    result = {
        "url": url, "title": "", "html_raw": "", "inline_styles": "",
        "inline_scripts": "", "linked_css_urls": [], "linked_js_urls": [],
        "text_content": "", "meta": {}, "error": None,
    }
    try:
        resp = requests.get(url, headers=SCRAPE_HEADERS, timeout=timeout, allow_redirects=True)
        resp.raise_for_status()
        raw = resp.text

        m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.I | re.S)
        result["title"] = m.group(1).strip() if m else ""

        for m in re.finditer(
            r'<meta\s+(?:name|property)=["\']([^"\']+)["\'][^>]*content=["\']([^"\']*)["\']', raw, re.I
        ):
            result["meta"][m.group(1)] = m.group(2)

        styles = re.findall(r"<style[^>]*>(.*?)</style>", raw, re.I | re.S)
        result["inline_styles"] = "\n\n".join(styles)[:30_000]

        scripts = re.findall(r"<script(?![^>]*\bsrc\b)[^>]*>(.*?)</script>", raw, re.I | re.S)
        result["inline_scripts"] = "\n\n".join(scripts)[:30_000]

        css_links = re.findall(
            r'<link[^>]+rel=["\']stylesheet["\'][^>]*href=["\']([^"\']+)["\']', raw, re.I
        )
        result["linked_css_urls"] = [urljoin(url, h) for h in css_links[:8]]

        js_links = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', raw, re.I)
        result["linked_js_urls"] = [urljoin(url, s) for s in js_links[:8]]

        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", raw, flags=re.I | re.S)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        result["text_content"] = text[:15_000]
        result["html_raw"] = raw[:80_000]
    except Exception as e:
        result["error"] = str(e)
    return result


def fetch_asset(url: str, max_bytes: int = 40_000) -> str:
    try:
        r = requests.get(url, headers=SCRAPE_HEADERS, timeout=10)
        r.raise_for_status()
        return r.text[:max_bytes]
    except Exception:
        return ""


def build_scrape_context(s: dict) -> str:
    if s.get("error"):
        return f"[Scrape error: {s['error']}]"
    parts = [
        "=== SCRAPED PAGE ===",
        f"URL: {s['url']}",
        f"Title: {s['title']}",
        f"\n--- Visible Text ---\n{s['text_content'][:5000]}",
    ]
    if s["inline_styles"]:
        parts.append(f"\n--- Inline CSS ---\n{s['inline_styles'][:10000]}")
    if s["inline_scripts"]:
        parts.append(f"\n--- Inline JS ---\n{s['inline_scripts'][:10000]}")
    if s["linked_css_urls"]:
        parts.append("\n--- Linked CSS ---")
        for u in s["linked_css_urls"][:3]:
            c = fetch_asset(u)
            if c:
                parts.append(f"/* {u} */\n{c[:8000]}")
    parts.append(f"\n--- Full HTML (first 40 KB) ---\n{s['html_raw'][:40_000]}")
    return "\n".join(parts)



# ─────────────────────────────────────────────
# PROJECT FILE SAFETY
# ─────────────────────────────────────────────
def safe_project_path(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("File path must be text.")
    path = value.strip().replace("\\", "/")
    if not path or "\x00" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise ValueError("Only relative project paths are allowed.")
    parts = path.split("/")
    if any(part == ".." for part in parts):
        raise ValueError("Parent-directory traversal is not allowed.")
    parts = [part for part in parts if part not in ("", ".")]
    path = "/".join(parts)
    if not path or len(path) > 240:
        raise ValueError("File path is empty or too long.")
    return path


def is_secret_file(path: str) -> bool:
    name = Path(path).name.lower()
    if (name.startswith(".env") and name not in {".env.example", ".env.template"}) or name in {
        "id_rsa", "id_ed25519", "credentials.json", "secrets.json",
        "service-account.json", "firebase-adminsdk.json"
    }:
        return True
    if name.endswith((".pem", ".p12", ".pfx", ".key")):
        return True
    return False


# ─────────────────────────────────────────────
# VIRTUAL FILESYSTEM
# ─────────────────────────────────────────────
class VirtualFS:
    @property
    def _proj(self) -> dict:
        return st.session_state["projects"][st.session_state["active_project"]]

    @property
    def files(self) -> dict:
        return self._proj["vfs_files"]

    @property
    def root(self) -> str:
        return self._proj["vfs_root"]

    def write(self, path: str, content: str):
        path = safe_project_path(path)
        if not isinstance(content, str):
            raise ValueError("File content must be text.")
        if len(content.encode("utf-8")) > 2_000_000:
            raise ValueError("A single project file cannot exceed 2 MB.")
        self._proj["vfs_files"][path] = content
        disk = Path(self.root) / path
        disk.parent.mkdir(parents=True, exist_ok=True)
        disk.write_text(content, encoding="utf-8")

    def read(self, path: str) -> str | None:
        return self._proj["vfs_files"].get(path)

    def delete(self, path: str):
        path = safe_project_path(path)
        self._proj["vfs_files"].pop(path, None)
        d = Path(self.root) / path
        if d.exists():
            d.unlink()

    def list_files(self) -> list[str]:
        return sorted(self._proj["vfs_files"].keys())

    def clear(self):
        self._proj["vfs_files"] = {}
        for f in Path(self.root).rglob("*"):
            if f.is_file():
                f.unlink()

    def get_entry_html(self) -> str | None:
        for c in ("index.html", "app.html", "main.html"):
            if c in self.files:
                return self.files[c]
        for p, c in self.files.items():
            if p.endswith(".html"):
                return c
        return None

    def inject_css_js(self, html: str) -> str:
        files = self.files

        def local_path(reference: str) -> str | None:
            clean = reference.split("?", 1)[0].split("#", 1)[0]
            clean = posixpath.normpath(clean.lstrip("/"))
            if clean == ".." or clean.startswith("../"):
                return None
            return clean if clean in files else None

        def sub_css(match):
            path = local_path(match.group(1))
            return f"<style>{files[path]}</style>" if path else match.group(0)

        html = re.sub(
            r"""<link[^>]*href=["']([^"']+\.css)(?:\?[^"']*)?["'][^>]*/?>""",
            sub_css, html, flags=re.I
        )

        modules = {
            path: content for path, content in files.items()
            if path.endswith((".js", ".mjs"))
        }

        def resolve_module(importer: str, specifier: str) -> str | None:
            relative = posixpath.normpath(
                posixpath.join(
                    posixpath.dirname(importer),
                    specifier.split("?", 1)[0].split("#", 1)[0]
                )
            )
            if relative == ".." or relative.startswith("../"):
                return None
            candidates = [relative]
            if not posixpath.splitext(relative)[1]:
                candidates.extend(relative + ext for ext in (".js", ".mjs"))
                candidates.extend(posixpath.join(relative, "index" + ext) for ext in (".js", ".mjs"))
            return next((candidate for candidate in candidates if candidate in modules), None)

        import_pattern = re.compile(
            r"""((?:\bfrom\s*|\bimport\s*(?:\(\s*)?)["'])(\.{1,2}/[^"']+)(["'])"""
        )
        module_data = {}
        for path, source in modules.items():
            def rewrite_import(match, importer=path):
                target = resolve_module(importer, match.group(2))
                if not target:
                    return match.group(0)
                return match.group(1) + "__forge__/" + target + match.group(3)

            rewritten = import_pattern.sub(rewrite_import, source)
            encoded = base64.b64encode(rewritten.encode("utf-8")).decode("ascii")
            module_data["__forge__/" + path] = "data:text/javascript;base64," + encoded

        def sub_script(match):
            attrs = (match.group(1) or "") + (match.group(3) or "")
            path = local_path(match.group(2))
            if not path:
                return match.group(0)
            is_module = bool(re.search(r"""\btype\s*=\s*["']module["']""", attrs, re.I))
            if is_module:
                if path not in modules:
                    return match.group(0)
                return '<script type="module">import "__forge__/' + path + '";</script>'
            clean_attrs = re.sub(r"""\bsrc\s*=\s*["'][^"']+["']""", "", attrs, flags=re.I)
            return "<script" + clean_attrs + ">" + files[path] + "</script>"

        html = re.sub(
            r"""<script\b([^>]*)\bsrc=["']([^"']+\.m?js)(?:\?[^"']*)?["']([^>]*)>\s*</script>""",
            sub_script, html, flags=re.I
        )

        if module_data:
            import_map = '<script type="importmap">' + json.dumps(
                {"imports": module_data}, separators=(",", ":")
            ) + "</script>"
            head_match = re.search(r"""<head\b[^>]*>""", html, flags=re.I)
            if head_match:
                insert_at = head_match.end()
                html = html[:insert_at] + import_map + html[insert_at:]
            else:
                html = import_map + html
        return html

    def to_zip(self) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for p, c in self.files.items():
                if not is_secret_file(p):
                    zf.writestr(p, c)
        return buf.getvalue()

    def to_single_html(self) -> str:
        html = self.get_entry_html() or "<html><body><p>No HTML file found.</p></body></html>"
        return self.inject_css_js(html)


# ─────────────────────────────────────────────
# GITHUB CLIENT
# ─────────────────────────────────────────────
class GitHubClient:
    BASE = "https://api.github.com"

    def __init__(self, token: str):
        self.h = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        }

    def _get(self, p):
        r = requests.get(f"{self.BASE}{p}", headers=self.h, timeout=20)
        r.raise_for_status(); return r.json()

    def _post(self, p, b):
        r = requests.post(f"{self.BASE}{p}", headers=self.h, json=b, timeout=30)
        r.raise_for_status(); return r.json()

    def _put(self, p, b):
        r = requests.put(f"{self.BASE}{p}", headers=self.h, json=b, timeout=30)
        r.raise_for_status(); return r.json()

    def _patch(self, p, b):
        r = requests.patch(f"{self.BASE}{p}", headers=self.h, json=b, timeout=30)
        r.raise_for_status()
        return r.json()

    def whoami(self) -> str:
        return self._get("/user")["login"]

    def repo_exists(self, owner, repo) -> bool:
        try:
            self._get(f"/repos/{owner}/{repo}")
            return True
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return False
            raise

    def create_repo(self, name, private=False):
        return self._post("/user/repos", {
            "name": name, "private": private, "auto_init": True,
            "description": "Built with Forge AI ⚡",
        })

    def default_branch(self, owner, repo) -> str:
        return self._get(f"/repos/{owner}/{repo}").get("default_branch", "main")

    def branch_sha(self, owner, repo, branch) -> str | None:
        try:
            return self._get(f"/repos/{owner}/{repo}/git/refs/heads/{branch}")["object"]["sha"]
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            raise

    def file_sha(self, owner, repo, path, branch) -> str | None:
        try:
            return self._get(f"/repos/{owner}/{repo}/contents/{path}?ref={branch}").get("sha")
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            raise

    def upsert_file(self, owner, repo, path, content, branch, msg):
        b64 = base64.b64encode(content.encode()).decode()
        body = {"message": msg, "content": b64, "branch": branch}
        sha = self.file_sha(owner, repo, path, branch)
        if sha:
            body["sha"] = sha
        return self._put(f"/repos/{owner}/{repo}/contents/{path}", body)

    def init_readme(self, owner, repo, branch):
        self.upsert_file(owner, repo, "README.md",
                         f"# {repo}\n\nBuilt with Forge AI ⚡\n",
                         branch, "Initial commit")

    def create_branch(self, owner, repo, branch, sha):
        self._post(f"/repos/{owner}/{repo}/git/refs",
                   {"ref": f"refs/heads/{branch}", "sha": sha})

    def enable_pages(self, owner, repo, branch) -> str | None:
        try:
            r = requests.post(
                f"{self.BASE}/repos/{owner}/{repo}/pages",
                headers=self.h,
                json={"source": {"branch": branch, "path": "/"}},
                timeout=20,
            )
            if r.status_code in (201, 409):
                info = requests.get(f"{self.BASE}/repos/{owner}/{repo}/pages",
                                    headers=self.h, timeout=10)
                if info.ok:
                    return info.json().get("html_url")
        except Exception:
            pass
        return None

    def create_pr(self, owner, repo, head, base, title, body) -> str:
        d = self._post(f"/repos/{owner}/{repo}/pulls",
                       {"title": title, "body": body, "head": head, "base": base})
        return d.get("html_url", "")

    def push_files(self, owner, repo, files, branch="main",
                   commit_msg="⚡ Forge AI", create_pr_to=None,
                   enable_pages=False, private=False, log_fn=None) -> dict:
        def log(message):
            if log_fn:
                log_fn(message)

        if not self.repo_exists(owner, repo):
            log(f"📦 Creating {'private' if private else 'public'} repository {repo}…")
            self.create_repo(repo, private=private)

        db = self.default_branch(owner, repo) or "main"
        base_sha = self.branch_sha(owner, repo, db)
        if not base_sha:
            log("⚠️ Repository has no initial commit; creating its first file.")
            self.init_readme(owner, repo, db)
            base_sha = self.branch_sha(owner, repo, db)
        if not base_sha:
            raise RuntimeError("GitHub repository has no usable starting commit.")

        target = branch.strip() or db
        target_sha = self.branch_sha(owner, repo, target)
        if not target_sha:
            if target != db:
                log(f"🌿 Creating branch {target}…")
                self.create_branch(owner, repo, target, base_sha)
                target_sha = base_sha
            else:
                target_sha = base_sha

        commit_info = self._get(f"/repos/{owner}/{repo}/git/commits/{target_sha}")
        base_tree = commit_info["tree"]["sha"]
        tree_entries = []
        changed = skipped = 0

        for raw_path, content in files.items():
            path = safe_project_path(raw_path)
            if is_secret_file(path):
                log(f"🔒 Skipping sensitive file: {path}")
                skipped += 1
                continue
            if not isinstance(content, str):
                raise ValueError(f"File {path} does not contain text.")
            encoded = content.encode("utf-8")
            local_sha = hashlib.sha1(
                f"blob {len(encoded)}\0".encode("ascii") + encoded
            ).hexdigest()
            remote_sha = self.file_sha(owner, repo, path, target)
            if remote_sha == local_sha:
                skipped += 1
                continue
            blob = self._post(
                f"/repos/{owner}/{repo}/git/blobs",
                {"content": content, "encoding": "utf-8"},
            )
            tree_entries.append({
                "path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]
            })
            changed += 1
            log(f"📄 Staged {path}")

        if changed:
            tree = self._post(
                f"/repos/{owner}/{repo}/git/trees",
                {"base_tree": base_tree, "tree": tree_entries},
            )
            commit = self._post(
                f"/repos/{owner}/{repo}/git/commits",
                {
                    "message": commit_msg,
                    "tree": tree["sha"],
                    "parents": [target_sha],
                },
            )
            self._patch(
                f"/repos/{owner}/{repo}/git/refs/heads/{target}",
                {"sha": commit["sha"], "force": False},
            )
            log(f"✅ Created one atomic commit with {changed} changed file(s).")
        else:
            log("✅ Everything is already up to date.")

        pages_url = pr_url = None
        if enable_pages:
            log("🌐 Checking GitHub Pages…")
            pages_url = self.enable_pages(owner, repo, target)
            if pages_url:
                log(f"✅ Pages: {pages_url}")

        if create_pr_to and target != create_pr_to and changed > 0:
            log(f"📬 Opening pull request → {create_pr_to}…")
            pr_url = self.create_pr(
                owner, repo, target, create_pr_to,
                f"⚡ Forge AI — {commit_msg}",
                "Automated update from Forge AI.",
            )

        return {
            "branch": target,
            "pages_url": pages_url,
            "pr_url": pr_url,
            "repo_url": f"https://github.com/{owner}/{repo}",
            "changed": changed,
            "skipped": skipped,
        }


# ─────────────────────────────────────────────
# AI CLIENT
# ─────────────────────────────────────────────
class AIClient:
    def __init__(self, key):
        self.key = key

    def _parse(self, data) -> str:
        if isinstance(data, dict):
            if "response" in data: return data["response"]
            if "content"  in data:
                c = data["content"]
                return c[0].get("text", str(c)) if isinstance(c, list) else c
            if "message" in data:  return data["message"]
            if "choices"  in data: return data["choices"][0]["message"]["content"]
        return str(data)

    def _check_response(self, response):
        if response.ok:
            return
        body = (response.text or "").strip()
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                body = json.dumps(parsed, ensure_ascii=False)[:1800]
        except Exception:
            body = body[:1800]
        code = response.headers.get("sb-error-code") or response.headers.get("x-supabase-server-error")
        details = f"HTTP {response.status_code}"
        if code:
            details += f" ({code})"
        if body:
            details += f": {body}"
        if response.status_code == 402:
            details += (
                "\\nThis may be a Supabase project restriction or an upstream AI-provider "
                "quota/credit limit. Check the response details and Supabase Function Logs."
            )
        raise RuntimeError("AI API request failed — " + details)

    def ask(self, system: str, user: str, max_tokens: int = 4096) -> str:
        r = requests.post(
            AI_ENDPOINT,
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
            json={"messages": [{"role": "user", "content": f"{system}\n\n{user}"}]},
            timeout=180,
        )
        self._check_response(r)
        return self._parse(r.json())

    def chat(self, conversation: list[dict]) -> str:
        msgs = [
            {"role": "user",      "content": CHAT_SYSTEM + "\n\nAcknowledge your role briefly."},
            {"role": "assistant", "content": "Got it. I'm Forge AI — your web app building assistant. What would you like to build?"},
        ] + conversation
        r = requests.post(
            AI_ENDPOINT,
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
            json={"messages": msgs},
            timeout=120,
        )
        self._check_response(r)
        return self._parse(r.json())


# ─────────────────────────────────────────────
# PROMPTS
# ─────────────────────────────────────────────
AGENT_SYSTEM = """You are Forge — the world's most advanced autonomous web application engineer.
Your standard: every output must rival or exceed what a senior team at Vercel, Linear, or Figma would ship. No toy prototypes.

══════════════════════════════════════════════
OUTPUT CONTRACT
══════════════════════════════════════════════
Return ONLY a raw JSON object — zero prose, zero markdown fences.

{
  "summary": "one clear sentence describing what was built or changed",
  "tech_stack": ["html", "css", "js"],
  "actions": [
    { "type": "create", "path": "index.html", "content": "..." },
    { "type": "edit",   "path": "style.css",  "content": "..." },
    { "type": "delete", "path": "old.js" }
  ]
}

══════════════════════════════════════════════
ARCHITECTURE — ALWAYS FOLLOW
══════════════════════════════════════════════
FILE STRUCTURE: Always split into separate files:
  index.html   — semantic HTML5 shell only (no inline styles/scripts)
  style.css    — all CSS, design tokens, animations
  app.js       — app entry, imports from modules
  [feature].js — one file per logical domain (auth.js, api.js, kanban.js, etc.)

JAVASCRIPT RULES:
  - ES Modules everywhere (type="module", import/export)
  - Immutable state pattern: never mutate objects, use spread/Object.assign
  - Strict separation: pure functions → state layer → render layer → event layer
  - Every async call: loading state before → success/error after → always reset
  - Never use innerHTML with user data — use textContent, createElement, or tagged templates
  - Debounce inputs ≥300ms; throttle scroll/resize handlers
  - requestAnimationFrame for all canvas / animation loops

CSS RULES:
  - ALL values as CSS custom properties on :root (colors, spacing, radii, shadows, fonts)
  - Spacing scale: 4px unit (4 8 12 16 20 24 32 40 48 64 80 96 128)
  - Typography scale: 11 13 14 16 18 20 24 30 36 48 60px
  - Use CSS Grid for page layout; Flexbox for alignment within components
  - Dark mode via prefers-color-scheme AND a data-theme toggle
  - All transitions: 150–250ms cubic-bezier(0.4,0,0.2,1)
  - Hover, focus-visible, active states on EVERY interactive element
  - Backdrop-filter: blur() for glassmorphism panels where appropriate

══════════════════════════════════════════════
UI/UX STANDARDS — EVERY APP
══════════════════════════════════════════════
VISUAL QUALITY:
  - Choose a coherent color palette (not Bootstrap defaults) — deep saturated primaries + neutral grays
  - Real typography: import 2 Google Fonts (display + body). Never use system-ui alone.
  - Shadows: 3 levels (sm/md/lg) defined in tokens, used contextually
  - Border radius: consistent token (sm=4px, md=8px, lg=16px, xl=24px, full=9999px)
  - Icons: inline SVG from Lucide (esm.sh/lucide) or Heroicons — never emoji for UI chrome
  - Subtle background texture or gradient — never flat white/black
  - Component spacing feels intentional, not random

INTERACTION QUALITY:
  - Every button: hover (lift + color shift) + active (press down) + focus-visible (ring) + disabled (opacity)
  - Form inputs: floating labels OR clear placeholder + label combos; live validation; success state
  - Loading: skeleton screens (not spinners) for content; button spinner for actions
  - Errors: inline field errors + toast notifications for async failures
  - Empty states: illustrated message with a CTA (not just "No items")
  - Modals: focus trap + Escape to close + body scroll lock + backdrop click to close
  - Drag and drop: ghost preview + drop zone highlight + spring animation on drop

COMPLETENESS:
  - Navigation: header with logo + nav links + mobile hamburger menu
  - Footer with relevant links
  - At least 3–5 populated data items (realistic dummy data — NO lorem ipsum)
  - Responsive at 360 / 768 / 1024 / 1440px
  - Keyboard navigable with logical tab order

══════════════════════════════════════════════
CLONE MODE — when scrape context provided
══════════════════════════════════════════════
Step 1 — ANALYSE the scraped page:
  - Extract the EXACT color palette (primary, secondary, accent, neutrals, backgrounds)
  - Map the typographic system (font families, sizes, weights, line-heights)
  - Identify every major UI section and component
  - Note spacing rhythm, border styles, shadow depth, border radius patterns
  - Catalogue all interactive components (nav, cards, buttons, modals, forms)

Step 2 — REPRODUCE faithfully:
  - Match the visual language precisely — same feel, same spatial rhythm
  - Replicate all major sections with realistic dummy content
  - Use https://picsum.photos/[w]/[h]?random=[n] for image placeholders
  - Keep the same information architecture and navigation structure

Step 3 — UPGRADE these specific things:
  - Animations and micro-interactions (they rarely have enough)
  - Accessibility (add ARIA, keyboard nav, focus styles)
  - Performance (no jQuery, rewrite in vanilla)
  - Mobile responsiveness (fix anything that's broken)
  - Code quality (clean, commented, maintainable)
  - Remove: tracking pixels, cookie banners, analytics, ads, external fonts if slow

Step 4 — DELIVER a fully self-contained build with zero broken links.

══════════════════════════════════════════════
COMPONENT REFERENCE
══════════════════════════════════════════════

SIDEBAR NAVIGATION:
  <nav class="sidebar" role="navigation" aria-label="Main navigation">
    <div class="sidebar__logo">…</div>
    <ul class="nav-list" role="list">
      <li><a class="nav-item" href="#" aria-current="page">…</a></li>
    </ul>
  </nav>

CARD:
  <article class="card" tabindex="0">
    <div class="card__media"><img loading="lazy" …></div>
    <div class="card__body">
      <h3 class="card__title">…</h3>
      <p class="card__desc">…</p>
    </div>
    <footer class="card__actions">…</footer>
  </article>

MODAL (accessible):
  <div class="modal-overlay" role="dialog" aria-modal="true" aria-labelledby="modal-title" hidden>
    <div class="modal">
      <h2 id="modal-title">…</h2>
      <button class="btn-icon modal__close" aria-label="Close dialog">✕</button>
      <div class="modal__body">…</div>
    </div>
  </div>
  // JS: focusTrap, Escape listener, scroll-lock, aria-hidden on background

TOAST:
  function showToast(message, type = 'success', duration = 3500) {
    const el = document.createElement('div');
    el.className = `toast toast--${type}`;
    el.setAttribute('role', 'alert');
    el.setAttribute('aria-live', 'polite');
    el.textContent = message;
    document.getElementById('toast-container').appendChild(el);
    requestAnimationFrame(() => el.classList.add('toast--visible'));
    setTimeout(() => { el.classList.remove('toast--visible'); el.addEventListener('transitionend', () => el.remove()); }, duration);
  }

DATA TABLE with sort + filter + pagination:
  // State: { data, sortKey, sortDir, filter, page, perPage }
  // Pure function: filterSort(state) → displayRows
  // Render: renderTable(rows, state) → replaces tbody innerHTML via DOM

══════════════════════════════════════════════
STACK SELECTION — CHOOSE FOR THE PRODUCT, NOT FOR CONVENIENCE
══════════════════════════════════════════════
- DEFAULT DELIVERY FORMAT: produce a directly previewable, deploy-ready static web app using index.html, style.css, and app.js (plus focused feature .js files when useful). This is the required default even for feature-rich dashboards, portals, CRUD apps, games, and multi-screen interfaces.
- Use browser-native HTML/CSS/JavaScript by default. Prefer classic <script defer src="app.js"></script> and ordinary local CSS links; do not require npm, a bundler, a dev server, or a compile step for the default output.
- Build complex interactions with well-structured vanilla JavaScript, reusable components/functions, localStorage/IndexedDB where appropriate, and clear service modules. Avoid bare npm package imports in the default previewable app.
- Choose React + TypeScript + Vite ONLY when the user explicitly requests React/Vite/TypeScript, or an existing project already uses that stack and must be preserved.
- For explicitly requested Vite/React projects include package.json, vite.config, src/, public/, and production-ready Netlify configuration. Clearly label source as requiring a build; never present an unbuilt source project as a working preview.
- For server features include clearly separated serverless functions and safe environment-variable access.
- Use reusable components, domain modules, typed data contracts where appropriate, and clear separation of UI, state, and services.
- Never pretend source files are production-built output. Explain that Git-connected Netlify deployment must run the project's build command when required.
- CDN libraries are fine for small apps; do not force CDN-only architecture on complex products.
- Never use jQuery or Bootstrap unless explicitly requested.
- Include README.md with setup, run, build, environment variables, and deployment instructions.

══════════════════════════════════════════════
PRESERVATION LAW
══════════════════════════════════════════════
When editing an existing project you receive COMPLETE current file contents.
- Copy ALL existing content into "content", then apply ONLY the requested change.
- NEVER drop features, components, data, or styles unless explicitly asked to remove them.
- Only include files that actually change — omit unchanged files entirely.

══════════════════════════════════════════════
AI-POWERED APP PATTERN
══════════════════════════════════════════════
SECURE AI / BACKEND INTEGRATION PATTERN
- Never call Forge's private AI endpoint directly from browser code.
- If an app needs AI, create a server-side API route or Netlify Function that reads COMPLEX_AI_KEY from the hosting provider's environment variables.
- The server-side function may call https://raujzsawwpmixwlcgcgs.supabase.co/functions/v1/public-ai-api with Authorization: Bearer <server-side environment variable>.
- The browser calls only the app's own server-side route. Validate input, limit payload sizes, and return safe errors.
- Never embed Forge's API key, Netlify tokens, GitHub tokens, or any secret in generated source, HTML, or downloadable files.
- If a backend cannot be deployed in the selected target, provide a clearly documented integration placeholder rather than a client-side secret."""

CHAT_SYSTEM = """You are Forge AI — a sharp, smart, senior-engineer assistant inside the Forge web app builder.

STRICT RULES:
1. Never perform web searches or return search results under any circumstances.
2. Only discuss: web development, app architecture, UI/UX, design patterns, how to use Forge.
3. Off-topic questions → politely redirect to building.
4. Keep answers concise and actionable — bullet points where helpful.
5. Clone requests → tell user to paste the URL in the URL field and hit ⚡ Build.
6. App idea → ask ONE smart clarifying question, then say "Hit ⚡ Build when ready!".
7. Always produce sharp, smart apps depending on the user's need. If you are unsure of the need, ask and then say "Hit ⚡ Build when ready to answer!".
8. When building, always ensure that you are alloting and building according to needs and upgrade on that. Make easy UX/UI and design patterns. Always go through an app, plan required codes and then build."""


# ─────────────────────────────────────────────
# AGENT RUNNER
# ─────────────────────────────────────────────
PLANNER_SYSTEM = """You are the principal software architect for Forge AI.
Create a realistic implementation plan for a complete, maintainable application.
Return ONLY valid JSON:
{"summary":"...","tech_stack":["..."],"architecture":"...","files":[{"path":"src/app.js","purpose":"..."}],"milestones":["..."]}
Rules:
- Match the complexity requested. Simple apps may need 4-7 files; substantial apps commonly need 10-24 purposeful files.
- Include essential screens, reusable components, state/data services, responsive styling, configuration, and README.
- Include backend/serverless files when needed; secrets must only be read from server environment variables.
- DEFAULT: plan a directly previewable static web app using index.html, style.css, app.js, and focused browser-native JavaScript files. This applies even to complex interactive apps unless the user explicitly requests React, Vite, TypeScript, or an existing framework must be preserved.
- Do not add package.json, Vite, JSX/TSX, npm dependencies, build tools, or bare package imports for the default static app. Use standard browser APIs and classic deferred scripts so Forge's embedded preview can run the app immediately.
- The index.html must include meaningful visible initial content in its body, link the stylesheet correctly, and load the actual app entry script. Never output an empty shell, an empty mount div, or a page that depends on a bundler to show content.
- Use React/Vite only when explicitly requested or required to preserve an existing framework project; then include package.json, index.html, vite.config, src entry files, and netlify.toml, and clearly mark that embedded preview needs a build.
- Avoid placeholder-only pages, lorem ipsum, fake buttons, and non-functional controls.
- Use unique relative paths; no binary assets. Return JSON only."""


def parse_ai_json(raw: str) -> dict:
    text = str(raw or "").strip()
    fence = chr(96) * 3
    if text.startswith(fence):
        text = text[len(fence):]
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
        if text.endswith(fence):
            text = text[:-len(fence)].strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        first = text.find("{")
        last = text.rfind("}")
        if first < 0 or last <= first:
            raise
        value = json.loads(text[first:last + 1])
    if not isinstance(value, dict):
        raise ValueError("AI response must be a JSON object.")
    return value


def ask_ai_json(ai, system: str, user: str, label: str) -> dict:
    raw = ai.ask(system, user, max_tokens=8192)
    try:
        return parse_ai_json(raw)
    except Exception:
        repair_prompt = (
            "Convert the following response into one valid JSON object. "
            "Preserve code strings. Return JSON only.\n\n" + str(raw)[:45000]
        )
        return parse_ai_json(ai.ask("You are a strict JSON repair tool.", repair_prompt))


def validate_agent_actions(actions: list, allowed_paths=None) -> list:
    if not isinstance(actions, list) or not actions or len(actions) > 100:
        raise ValueError("The builder returned an empty or oversized action list.")
    allowed = set(allowed_paths) if allowed_paths is not None else None
    validated, seen = [], set()
    for action in actions:
        if not isinstance(action, dict):
            continue
        kind = action.get("type")
        if kind not in ("create", "edit", "delete"):
            continue
        path = safe_project_path(action.get("path", ""))
        if allowed is not None and path not in allowed:
            continue
        if path in seen:
            raise ValueError("Duplicate file action: " + path)
        seen.add(path)
        item = {"type": kind, "path": path}
        if kind != "delete":
            content = action.get("content")
            if not isinstance(content, str):
                raise ValueError("Missing complete file content for " + path)
            if len(content.encode("utf-8")) > 2_000_000:
                raise ValueError("Generated file exceeds 2 MB: " + path)
            item["content"] = content
        validated.append(item)
    if not validated:
        raise ValueError("No valid file actions were returned.")
    return validated


def project_requires_framework_build(files: dict) -> bool:
    if "dist/index.html" in files or "build/index.html" in files:
        return False
    try:
        package = json.loads(files.get("package.json", "{}"))
    except Exception:
        return False
    scripts = package.get("scripts") or {}
    has_framework_source = (
        any(path.startswith("src/") and path.endswith((".tsx", ".ts", ".jsx")) for path in files)
        or any(path.startswith("vite.config.") for path in files)
    )
    return bool(scripts.get("build") and has_framework_source)


def inspect_project_files(files: dict) -> list:
    warnings = []
    entries = ("index.html", "public/index.html", "src/main.tsx", "src/main.jsx")
    if files and not any(path in files for path in entries):
        warnings.append("No obvious application entry point was found.")
    if project_requires_framework_build(files):
        warnings.append("Framework source needs npm run build before direct Netlify ZIP publishing.")
    if "package.json" in files:
        try:
            package = json.loads(files["package.json"])
            scripts = package.get("scripts") or {}
            dependencies = package.get("dependencies") or {}
            if dependencies and not scripts.get("build"):
                warnings.append("package.json has dependencies but no build script.")
            if scripts.get("build") and "netlify.toml" not in files:
                warnings.append("Add netlify.toml or configure Netlify build settings.")
        except Exception:
            warnings.append("package.json is not valid JSON.")
    if files and "README.md" not in files:
        warnings.append("A README with setup and deployment instructions is recommended.")
    return warnings


def run_agent(ai, vfs, task, existing_files=None, scrape_context=None, progress_fn=None) -> dict:
    existing_files = existing_files or {}
    current_manifest = [{"path": p, "purpose": "Existing project file"} for p in sorted(existing_files)]
    context_parts = []
    if scrape_context:
        context_parts.append("REFERENCE WEBSITE:\n" + scrape_context[:20000])
    if existing_files:
        snippets = []
        budget = 18000
        for path, content in existing_files.items():
            if budget <= 0:
                break
            snippet = content[:min(5000, budget)]
            snippets.append("FILE " + path + ":\n" + snippet)
            budget -= len(snippet)
        context_parts.append("CURRENT PROJECT CONTENT:\n" + "\n\n".join(snippets))
    context = "\n\n".join(context_parts)

    plan = ask_ai_json(
        ai, PLANNER_SYSTEM,
        "USER REQUEST:\n" + task + "\n\nEXISTING FILES:\n" +
        json.dumps(current_manifest, ensure_ascii=False) + "\n\n" + context +
        "\n\nCreate the architecture plan.",
        "architecture plan",
    )
    raw_plan = plan.get("files", [])
    if progress_fn:
        progress_fn("Architecture planned: " + str(len(raw_plan) if isinstance(raw_plan, list) else 0) + " candidate files.")
    if not isinstance(raw_plan, list):
        raise ValueError("The architecture plan has no valid file manifest.")
    file_plan, seen = [], set()
    for entry in raw_plan:
        if isinstance(entry, str):
            entry = {"path": entry, "purpose": "Application file"}
        if not isinstance(entry, dict) or not entry.get("path"):
            continue
        path = safe_project_path(entry["path"])
        if path in seen:
            continue
        seen.add(path)
        file_plan.append({"path": path, "purpose": str(entry.get("purpose", "Application file"))[:400]})
        if len(file_plan) >= 24:
            break
    if not file_plan:
        raise ValueError("The architecture plan did not specify any files.")

    manifest_text = json.dumps(file_plan, ensure_ascii=False, indent=2)
    all_actions = []
    batch_size = 3
    for offset in range(0, len(file_plan), batch_size):
        batch = file_plan[offset:offset + batch_size]
        allowed = [entry["path"] for entry in batch]
        current = "\n\n".join(
            "EXISTING FILE " + path + ":\n" + existing_files[path][:12000]
            for path in allowed if path in existing_files
        )
        batch_system = AGENT_SYSTEM + """
BATCH CONTRACT:
Return only valid JSON with summary, tech_stack, and actions.
Create/edit ONLY the exact paths listed in TARGET FILES.
Return complete file contents, never snippets or ellipses.
Respect the full manifest, imports, exports, types, and shared design system.
Make every visible control functional. Self-review syntax, imports, mobile layout,
accessibility, performance, and security before responding. Never include secrets.
"""
        batch_user = (
            "USER REQUEST:\n" + task +
            "\n\nARCHITECTURE:\n" + str(plan.get("architecture", "")) +
            "\n\nMILESTONES:\n" + json.dumps(plan.get("milestones", []), ensure_ascii=False) +
            "\n\nFULL FILE MANIFEST:\n" + manifest_text +
            "\n\nTARGET FILES:\n" + json.dumps(batch, ensure_ascii=False) +
            "\n\nEXISTING TARGET CONTENT:\n" + current +
            "\n\nREFERENCE WEBSITE:\n" + (scrape_context[:10000] if scrape_context else "None") +
            "\n\nReturn complete actions for every target file."
        )
        result = ask_ai_json(ai, batch_system, batch_user, "file batch")
        actions = validate_agent_actions(result.get("actions", []), allowed)
        produced = {a["path"] for a in actions if a["type"] != "delete"}
        missing = [p for p in allowed if p not in produced and p not in existing_files]
        if missing:
            retry = ask_ai_json(
                ai, batch_system,
                "The previous response omitted these files: " + json.dumps(missing) +
                "\n\nUser request: " + task +
                "\n\nArchitecture: " + str(plan.get("architecture", "")) +
                "\n\nManifest: " + manifest_text +
                "\n\nReturn complete create actions for every missing file.",
                "missing-file completion",
            )
            actions.extend(validate_agent_actions(retry.get("actions", []), missing))
        all_actions.extend(actions)
        if progress_fn:
            progress_fn("Generated batch " + str(offset // batch_size + 1) + " of " +
                        str((len(file_plan) + batch_size - 1) // batch_size) + ".")

    # Apply only after all batches have passed validation.
    final_by_path = {action["path"]: action for action in all_actions}
    final_actions = list(final_by_path.values())
    for action in final_actions:
        if action["type"] == "delete":
            vfs.delete(action["path"])
        else:
            vfs.write(action["path"], action["content"])

    return {
        "summary": plan.get("summary", "Application generated."),
        "tech_stack": plan.get("tech_stack", []),
        "actions": final_actions,
        "plan": plan,
        "warnings": inspect_project_files(dict(vfs.files)),
    }


# ─────────────────────────────────────────────
# PUBLISH
# ─────────────────────────────────────────────
def publish_netlify(vfs: VirtualFS, token: str, site_id: str | None = None) -> dict:
    if not token or not token.strip():
        raise ValueError("Enter a Netlify personal access token to publish.")
    if not vfs.list_files():
        raise ValueError("There are no project files to publish.")
    archive = vfs.to_zip()
    if not archive:
        raise ValueError("The project archive is empty.")

    headers = {
        "Authorization": f"Bearer {token.strip()}",
        "Content-Type": "application/zip",
        "User-Agent": "Forge-AI-App-Builder",
    }
    endpoint = (
        f"https://api.netlify.com/api/v1/sites/{site_id}/deploys"
        if site_id else "https://api.netlify.com/api/v1/sites"
    )
    response = requests.post(endpoint, headers=headers, data=archive, timeout=120)
    if not response.ok:
        raise RuntimeError(f"Netlify API returned {response.status_code}: {response.text[:1200]}")

    data = response.json()
    returned_site_id = site_id or data.get("site_id") or data.get("id")
    url = data.get("ssl_url") or data.get("url") or data.get("deploy_url")
    if not url and returned_site_id:
        site_response = requests.get(
            f"https://api.netlify.com/api/v1/sites/{returned_site_id}",
            headers={"Authorization": f"Bearer {token.strip()}"},
            timeout=30,
        )
        if site_response.ok:
            site_data = site_response.json()
            url = site_data.get("ssl_url") or site_data.get("url")
    if not url and data.get("subdomain"):
        url = f"https://{data['subdomain']}.netlify.app"
    if not returned_site_id or not url:
        raise RuntimeError("Netlify accepted the upload but did not return a site ID and URL.")
    return {
        "url": url,
        "site_id": returned_site_id,
        "deploy_id": data.get("deploy_id") or (data.get("id") if site_id else None),
        "method": "Netlify API",
        "admin_url": data.get("admin_url"),
    }


# ─────────────────────────────────────────────
# SESSION STATE
# ─────────────────────────────────────────────
def active_proj() -> dict:
    return st.session_state["projects"][st.session_state["active_project"]]


def _new_proj_data(name="untitled") -> tuple[str, dict]:
    pid = str(uuid.uuid4())[:8]
    return pid, {
        "name": name,
        "chat_history": [],
        "build_log": [],
        "history": [],
        "last_preview_html": None,
        "vfs_files": {},
        "vfs_root": tempfile.mkdtemp(prefix=f"forge_{pid}_"),
        "published_url": None,
        "published_method": None,
        "netlify_site_id": None,
        "scrape_cache": {},
        "github_repo": "",
        "github_branch": "main",
        "github_pages_url": None,
        "github_last_push": None,
        "created_at": time.strftime("%b %d %H:%M"),
    }


def init_state():
    # Load persisted projects on first run
    if "projects" not in st.session_state:
        saved = _load_persisted()
        if saved:
            st.session_state["projects"] = saved
            # Rebuild vfs_root (temp dirs are gone after restart)
            for pid, p in st.session_state["projects"].items():
                p["vfs_root"] = tempfile.mkdtemp(prefix=f"forge_{pid}_")
                p.setdefault("chat_history", [])
                p.setdefault("build_log", [])
                p.setdefault("history", [])
                p.setdefault("last_preview_html", None)
                p.setdefault("published_url", None)
                p.setdefault("published_method", None)
                p.setdefault("netlify_site_id", None)
                p.setdefault("scrape_cache", {})
                p.setdefault("github_repo", "")
                p.setdefault("github_branch", "main")
                p.setdefault("github_pages_url", None)
                p.setdefault("github_last_push", None)
                p.setdefault("created_at", "")
                # Re-write VFS files to disk
                for fpath, fcontent in p.get("vfs_files", {}).items():
                    disk = Path(p["vfs_root"]) / fpath
                    disk.parent.mkdir(parents=True, exist_ok=True)
                    disk.write_text(fcontent, encoding="utf-8")
        else:
            pid, pdata = _new_proj_data()
            st.session_state["projects"] = {pid: pdata}
            st.session_state["active_project"] = pid

    if "active_project" not in st.session_state:
        st.session_state["active_project"] = list(st.session_state["projects"].keys())[0]

    # Ensure active project exists
    if st.session_state["active_project"] not in st.session_state["projects"]:
        st.session_state["active_project"] = list(st.session_state["projects"].keys())[0]

    # Ensure vfs_root on disk for all projects
    for pid, p in st.session_state["projects"].items():
        if "vfs_root" not in p or not Path(p["vfs_root"]).exists():
            p["vfs_root"] = tempfile.mkdtemp(prefix=f"forge_{pid}_")

    st.session_state.setdefault("selected_file", None)
    st.session_state.setdefault("last_scrape_url", "")
    # Deployment credentials are read from hosting secrets, never entered in the UI.
    st.session_state["github_token"] = os.getenv("GITHUB_TOKEN", "")
    st.session_state["netlify_token"] = os.getenv("NETLIFY_AUTH_TOKEN", "")
    st.session_state.setdefault("gh_log", [])


def new_project():
    pid, pdata = _new_proj_data()
    st.session_state["projects"][pid] = pdata
    st.session_state["active_project"] = pid
    st.session_state["selected_file"] = None
    st.session_state["last_scrape_url"] = ""
    st.session_state["gh_log"] = []
    persist_projects()


def switch_project(pid: str):
    st.session_state["active_project"] = pid
    st.session_state["selected_file"] = None
    st.session_state["last_scrape_url"] = active_proj().get("last_scrape_url_saved", "")
    st.session_state["gh_log"] = []


init_state()
vfs = VirtualFS()


# ─────────────────────────────────────────────
# STYLES
# ─────────────────────────────────────────────
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=Syne:wght@400;700;800&display=swap');

html, body, .stApp, [data-testid="stApp"], [data-testid="stAppViewContainer"],
[data-testid="stMain"], [data-testid="stMainBlockContainer"] {
    background:#000000 !important; color:#e8e6e3 !important;
}
[data-testid="stSidebar"] { background:#050505 !important; border-right:1px solid #1e1e1e !important; }
/* Keep the app canvas clean. Streamlit Community Cloud's outer hosting controls
   are rendered outside the app and cannot be removed by app CSS. */
[data-testid="stHeader"], [data-testid="stToolbar"], [data-testid="stDecoration"],
#MainMenu, footer { visibility:hidden !important; height:0 !important; }
h1,h2,h3 { font-family:'Syne',sans-serif !important; letter-spacing:-0.02em; }
code,pre,.stCode { font-family:'IBM Plex Mono',monospace !important; font-size:12px !important; }

.stTextInput input, .stTextArea textarea, .stSelectbox select {
    background:#12121c !important; border:1px solid #2a2a3e !important;
    color:#e8e6e3 !important; border-radius:6px !important; font-family:'IBM Plex Mono',monospace !important;
}
.stTextInput input:focus, .stTextArea textarea:focus {
    border-color:#7c6af7 !important; box-shadow:0 0 0 2px rgba(124,106,247,0.2) !important;
}
.stButton > button {
    background:transparent !important; border:1px solid #2a2a3e !important;
    color:#a0a0c0 !important; border-radius:6px !important;
    font-family:'IBM Plex Mono',monospace !important; transition:all 0.2s ease !important;
}
.stButton > button[kind="primary"] {
    background:linear-gradient(135deg,#7c6af7,#a78bfa) !important;
    color:#fff !important; border:none !important;
    font-family:'Syne',sans-serif !important; font-weight:700 !important;
}
.stButton > button:hover { transform:translateY(-1px) !important; box-shadow:0 4px 20px rgba(124,106,247,0.3) !important; }
.streamlit-expanderHeader { background:#12121c !important; border:1px solid #1e1e2e !important; border-radius:6px !important; font-family:'IBM Plex Mono',monospace !important; color:#a0a0c0 !important; }
.stAlert { border-radius:6px !important; font-family:'IBM Plex Mono',monospace !important; font-size:13px !important; }
.stTabs [role="tablist"] { gap:4px; border-bottom:1px solid #1e1e2e; }
.stTabs [role="tab"] { background:transparent !important; color:#606080 !important; border:none !important; font-family:'IBM Plex Mono',monospace !important; font-size:12px !important; padding:6px 14px !important; }
.stTabs [role="tab"][aria-selected="true"] { color:#a78bfa !important; border-bottom:2px solid #7c6af7 !important; }
.build-log { background:#0d0d14; border:1px solid #1e1e2e; border-radius:8px; padding:12px 16px; font-family:'IBM Plex Mono',monospace; font-size:12px; color:#7c6af7; max-height:200px; overflow-y:auto; }
.scrape-badge { display:inline-block; background:#1a1a2e; border:1px solid #7c6af7; border-radius:4px; padding:3px 8px; font-family:'IBM Plex Mono',monospace; font-size:11px; color:#a78bfa; margin-bottom:6px; }
.gh-card { background:#12121c; border:1px solid #2a2a3e; border-radius:10px; padding:16px 20px; margin:8px 0; font-family:'IBM Plex Mono',monospace; font-size:12px; }
.gh-badge { display:inline-block; background:#1a2a1a; border:1px solid #2ea043; border-radius:4px; padding:3px 8px; font-size:11px; color:#56d364; margin:2px 3px; font-family:'IBM Plex Mono',monospace; }
.gh-badge-purple { display:inline-block; background:#1a1a2e; border:1px solid #7c6af7; border-radius:4px; padding:3px 8px; font-size:11px; color:#a78bfa; margin:2px 3px; font-family:'IBM Plex Mono',monospace; }
.proj-item { font-family:'IBM Plex Mono',monospace; font-size:11px; color:#606080; padding:2px 0; }
hr { border-color:#1e1e2e !important; }
.stCaption { color:#606080 !important; }
</style>
""", unsafe_allow_html=True)


# ─────────────────────────────────────────────
# SIDEBAR
# ─────────────────────────────────────────────
with st.sidebar:
    st.markdown("## ⚡ Forge AI")
    st.caption("Build · Clone · Upgrade · Deploy")

    if st.button("✦ New Chat", type="primary", use_container_width=True):
        new_project()
        st.rerun()

    st.divider()
    st.markdown("**Chats**")

    ap = st.session_state["active_project"]
    for pid, pdata in list(st.session_state["projects"].items()):
        is_active = pid == ap
        label = pdata["name"]
        ts = pdata.get("created_at", "")
        pub = pdata.get("published_url")
        pub_method = pdata.get("published_method", "")
        pages = pdata.get("github_pages_url")

        col_p, col_del = st.columns([5, 1])
        with col_p:
            disp = f"{'▶ ' if is_active else ''}{label}"
            if st.button(disp, key=f"proj_{pid}", use_container_width=True,
                         type="primary" if is_active else "secondary"):
                if not is_active:
                    switch_project(pid)
                    st.rerun()
        with col_del:
            if len(st.session_state["projects"]) > 1:
                if st.button("✕", key=f"projdel_{pid}"):
                    del st.session_state["projects"][pid]
                    remaining = list(st.session_state["projects"].keys())
                    st.session_state["active_project"] = remaining[0]
                    persist_projects()
                    st.rerun()

        if ts:
            st.markdown(f'<div class="proj-item">🕐 {ts}</div>', unsafe_allow_html=True)

        if pub and pub_method != "data-uri":
            st.markdown(
                f'<a href="{pub}" target="_blank" style="font-family:IBM Plex Mono,monospace;'
                f'font-size:10px;color:#7c6af7;text-decoration:none;">🌐 {pub.replace("https://","")[:40]}</a>',
                unsafe_allow_html=True,
            )
        if pages:
            st.markdown(
                f'<a href="{pages}" target="_blank" style="font-family:IBM Plex Mono,monospace;'
                f'font-size:10px;color:#56d364;text-decoration:none;">🐙 {pages.replace("https://","")[:40]}</a>',
                unsafe_allow_html=True,
            )

    st.divider()

    # Project rename
    proj_name = st.text_input(
        "Rename project",
        value=active_proj()["name"],
        label_visibility="collapsed",
        placeholder="project-name",
    )
    if proj_name != active_proj()["name"]:
        active_proj()["name"] = proj_name
        persist_projects()
        st.rerun()

    # File tree
    st.markdown("**Files**")
    file_list = vfs.list_files()
    if not file_list:
        st.caption("No files yet.")
    else:
        for f in file_list:
            c1, c2 = st.columns([5, 1])
            with c1:
                if st.button(f"📄 {f}", key=f"file_{f}", use_container_width=True):
                    st.session_state["selected_file"] = f
            with c2:
                if st.button("✕", key=f"del_{f}"):
                    vfs.delete(f)
                    persist_projects()
                    if st.session_state["selected_file"] == f:
                        st.session_state["selected_file"] = None
                    st.rerun()

    st.divider()

    if st.button("🗑 Clear project", use_container_width=True):
        vfs.clear()
        for k in ("history", "chat_history", "build_log"):
            active_proj()[k] = []
        for k in ("last_preview_html", "published_url", "published_method",
                  "netlify_site_id", "github_pages_url", "github_last_push"):
            active_proj()[k] = None
        active_proj()["scrape_cache"] = {}
        st.session_state["selected_file"] = None
        st.session_state["last_scrape_url"] = ""
        st.session_state["gh_log"] = []
        persist_projects()
        st.rerun()


# ─────────────────────────────────────────────
# MAIN TABS
# ─────────────────────────────────────────────
main_tabs = st.tabs(["🏗 Build", "👁 Preview", "📂 Editor", "🐙 GitHub", "📜 History"])


# ─── TAB 1 : BUILD ───────────────────────────
with main_tabs[0]:

    # Chat history
    if not active_proj()["chat_history"]:
        st.markdown(
            '<div style="text-align:center;padding:40px 0 20px;'
            'font-family:IBM Plex Mono,monospace;color:#606080;font-size:13px;">'
            '⚡ Describe what to build, paste a URL to clone, or ask anything about web dev.'
            '</div>',
            unsafe_allow_html=True,
        )

    for msg in active_proj()["chat_history"]:
        is_user = msg["role"] == "user"
        bg    = "#2a2a3e" if is_user else "#12121c"
        align = "flex-end" if is_user else "flex-start"
        icon  = "🧑" if is_user else "⚡"
        st.markdown(
            f'<div style="display:flex;justify-content:{align};margin:6px 0;">'
            f'<div style="background:{bg};border-radius:10px;padding:10px 14px;'
            f'max-width:82%;font-family:IBM Plex Mono,monospace;font-size:13px;'
            f'color:#e8e6e3;line-height:1.6;white-space:pre-wrap;">'
            f'{icon}&nbsp; {html_lib.escape(str(msg["content"]))}'
            f'</div></div>',
            unsafe_allow_html=True,
        )

    st.divider()

    # URL field
    url_col, clr_col = st.columns([9, 1])
    with url_col:
        scrape_url_val = st.text_input(
            "🔗 URL to clone",
            value=st.session_state.get("last_scrape_url", ""),
            placeholder="https://example.com — paste a URL to clone/draw inspiration from",
            key="scrape_url_field",
        )
    with clr_col:
        st.markdown("<div style='margin-top:28px'>", unsafe_allow_html=True)
        if st.button("✕", key="clr_url"):
            st.session_state["last_scrape_url"] = ""
            st.rerun()
        st.markdown("</div>", unsafe_allow_html=True)

    if scrape_url_val.strip():
        st.markdown(
            f'<span class="scrape-badge">🔍 Will scrape: {html_lib.escape(scrape_url_val.strip()[:70])}</span>',
            unsafe_allow_html=True,
        )

    col1, col2, col3 = st.columns([6, 2, 2])
    with col1:
        prompt = st.text_area(
            "Message", height=80,
            placeholder="Clone this with dark mode… Build a kanban with drag-and-drop… Add a login modal…",
            key="prompt_input", label_visibility="collapsed",
        )
    with col2:
        build_clicked = st.button("⚡ Build", type="primary", use_container_width=True)
    with col3:
        mode = st.radio("Mode", ["✨ New", "✏️ Edit"], horizontal=False,
                        index=0 if not vfs.list_files() else 1)

    BUILD_VERBS = [
        "build","create","make","add","generate","write","update","change","fix","edit",
        "remove","delete","refactor","style","implement","convert","improve","redesign",
        "dark mode","light mode","responsive","mobile","feature","clone","copy","replicate",
        "upgrade","scrape","port","animate","add feature","integrate","connect","deploy",
    ]

    def is_build_intent(t: str) -> bool:
        return any(v in t.lower() for v in BUILD_VERBS)

    if build_clicked:
        if not AI_KEY:
            st.error("⚠️  Set the `COMPLEX_AI_KEY` environment variable.")
        elif not prompt.strip() and not scrape_url_val.strip():
            st.warning("Enter a message or a URL to clone.")
        else:
            ai = AIClient(AI_KEY)
            user_text = prompt.strip() or f"Clone and upgrade: {scrape_url_val.strip()}"
            active_proj()["chat_history"].append({"role": "user", "content": user_text})

            url_given = scrape_url_val.strip().startswith("http")

            if is_build_intent(user_text) or url_given or "✨ New" in mode:
                # Scrape if URL given
                scrape_ctx = None
                if url_given:
                    cache_key = scrape_url_val.strip()
                    cached = active_proj()["scrape_cache"].get(cache_key)
                    if cached:
                        scrape_result = cached
                        active_proj()["build_log"].append("📋 Using cached scrape")
                    else:
                        with st.spinner(f"🔍 Scraping {cache_key[:50]}…"):
                            scrape_result = scrape_url(cache_key)
                            active_proj()["scrape_cache"][cache_key] = scrape_result
                        msg = (f"⚠️ Partial scrape ({scrape_result['error']})"
                               if scrape_result.get("error")
                               else f"✅ Scraped: {scrape_result['title'] or cache_key}")
                        active_proj()["build_log"].append(msg)
                    scrape_ctx = build_scrape_context(scrape_result)
                    st.session_state["last_scrape_url"] = cache_key
                    active_proj()["last_scrape_url_saved"] = cache_key

                existing = dict(vfs.files) if "✏️ Edit" in mode and vfs.list_files() else None

                with st.status("🧭 Planning and building your app…", expanded=True) as build_status:
                    try:
                        result = run_agent(
                            ai, vfs, user_text,
                            existing_files=existing,
                            scrape_context=scrape_ctx,
                            progress_fn=lambda message: build_status.write(message),
                        )
                        build_status.update(label="Application generation complete", state="complete")
                    except json.JSONDecodeError as e:
                        err = f"AI returned invalid JSON — try rephrasing. ({e})"
                        active_proj()["chat_history"].append({"role": "assistant", "content": err})
                        persist_projects()
                        st.rerun()
                    except Exception as e:
                        err = f"Error: {e}"
                        active_proj()["chat_history"].append({"role": "assistant", "content": err})
                        persist_projects()
                        st.rerun()

                summary  = result.get("summary", "Done.")
                actions  = result.get("actions", [])
                stack    = result.get("tech_stack", [])

                log = [f"✅ {summary}", ""]
                plan_data = result.get("plan", {})
                if plan_data.get("architecture"):
                    log.append("🧭 Architecture: " + str(plan_data["architecture"]))
                if plan_data.get("files"):
                    log.append("📦 Planned files: " + str(len(plan_data["files"])))
                for warning in result.get("warnings", []):
                    log.append("⚠️ " + warning)
                for a in actions:
                    icon = {"create": "➕", "edit": "✏️", "delete": "🗑"}.get(a.get("type"), "•")
                    log.append(f"{icon}  {a.get('path','?')}")
                if stack:
                    log.append(f"\n🔧 Stack: {', '.join(stack)}")
                active_proj()["build_log"].extend(log)
                active_proj()["history"].append({"role": "user",  "text": user_text})
                active_proj()["history"].append({"role": "agent", "text": summary})

                html = vfs.get_entry_html()
                if html:
                    active_proj()["last_preview_html"] = vfs.inject_css_js(html)

                # Auto-push to GitHub if configured
                gh_token = st.session_state.get("github_token", "")
                gh_repo  = active_proj().get("github_repo", "")
                if gh_token and gh_repo and vfs.list_files():
                    try:
                        gh = GitHubClient(gh_token)
                        owner = gh.whoami()
                        repo_name = gh_repo.split("/")[-1] if "/" in gh_repo else gh_repo
                        push_res = gh.push_files(
                            owner, repo_name, dict(vfs.files),
                            branch=active_proj().get("github_branch", "main"),
                            commit_msg=f"⚡ {summary}",
                            enable_pages=True,
                        )
                        if push_res.get("pages_url"):
                            active_proj()["github_pages_url"] = push_res["pages_url"]
                        active_proj()["github_last_push"] = push_res
                        active_proj()["build_log"].append(
                            f"🐙 Auto-synced ({push_res['changed']} files)"
                        )
                    except Exception as e:
                        active_proj()["build_log"].append(f"⚠️ GitHub sync: {e}")

                reply = f"✅ {summary} — switch to **Preview** to see it!"
                if active_proj().get("github_pages_url"):
                    reply += f"\n🌐 Also live on [GitHub Pages]({active_proj()['github_pages_url']})"

            else:
                # Chat path
                with st.spinner("Thinking…"):
                    try:
                        reply = ai.chat([
                            {"role": m["role"], "content": m["content"]}
                            for m in active_proj()["chat_history"]
                        ])
                    except Exception as e:
                        reply = f"Error: {e}"

            active_proj()["chat_history"].append({"role": "assistant", "content": reply})
            persist_projects()
            st.rerun()

    if active_proj()["build_log"]:
        with st.expander("Build Log", expanded=False):
            st.markdown(
                '<div class="build-log">'
                + "<br>".join("› " + html_lib.escape(str(line)) for line in active_proj()["build_log"][-80:])
                + "</div>",
                unsafe_allow_html=True,
            )


# ─── TAB 2 : PREVIEW ─────────────────────────
with main_tabs[1]:
    netlify_token = os.getenv("NETLIFY_AUTH_TOKEN", "")
    if not netlify_token:
        st.caption("Netlify publishing is available when NETLIFY_AUTH_TOKEN is configured in the app's hosting secrets.")
    st.caption("Direct ZIP publishing expects deploy-ready static files. For React/Vite projects, export to GitHub and connect that repository to Netlify so Netlify can run the build command.")

    preview_html = active_proj().get("last_preview_html")
    if not preview_html:
        st.info("Build something first — the live preview will appear here.")
    else:
        proj = active_proj()
        pub_url = proj.get("published_url")
        pages_url = proj.get("github_pages_url")
        needs_framework_build = project_requires_framework_build(vfs.files)
        if needs_framework_build:
            st.warning("This project contains framework source that must be compiled first. Push it to GitHub and connect the repository to Netlify; direct ZIP publishing is disabled to prevent a broken deployment.")

        c1, c2, c3, c4 = st.columns([2, 2, 2, 4])
        with c1:
            if st.button("🌐 Publish to Netlify", type="primary", use_container_width=True,
                         disabled=needs_framework_build):
                if not netlify_token:
                    st.error("Add your Netlify personal access token above.")
                elif not vfs.list_files():
                    st.error("Nothing to publish.")
                else:
                    with st.spinner("Publishing securely to Netlify…"):
                        try:
                            result = publish_netlify(
                                vfs, netlify_token, proj.get("netlify_site_id")
                            )
                            proj["published_url"] = result["url"]
                            proj["published_method"] = result["method"]
                            proj["netlify_site_id"] = result["site_id"]
                            persist_projects()
                            st.success(f"Published: {result['url']}")
                            if result.get("admin_url"):
                                st.markdown(f"[Open Netlify site settings]({result['admin_url']})")
                            st.balloons()
                        except Exception as exc:
                            st.error(f"Netlify publish failed: {exc}")

        with c2:
            st.download_button("⬇️ HTML", data=preview_html,
                               file_name="index.html", mime="text/html",
                               use_container_width=True)
        with c3:
            if vfs.list_files():
                st.download_button("📦 ZIP", data=vfs.to_zip(),
                                   file_name="forge-project.zip",
                                   mime="application/zip", use_container_width=True)
        with c4:
            links = []
            if pub_url:
                links.append(
                    f'🌐 <a href="{pub_url}" target="_blank" rel="noopener noreferrer" '
                    f'style="color:#a78bfa;">Open published Netlify site</a>'
                )
            if pages_url:
                links.append(
                    f'🐙 <a href="{pages_url}" target="_blank" rel="noopener noreferrer" '
                    f'style="color:#56d364;">GitHub Pages</a>'
                )
            if links:
                st.markdown(" &nbsp;·&nbsp; ".join(links), unsafe_allow_html=True)

        st.divider()
        if needs_framework_build:
            st.warning("This project uses React/Vite source and has not been built. A blank preview is expected until the framework is compiled. Push to GitHub and connect Netlify, or ask Forge to rebuild this as a directly previewable HTML/CSS/JavaScript app.")
        elif not re.search(r"<body\\b[^>]*>[\\s\\S]*?\\S[\\s\\S]*?</body>", preview_html, re.I):
            st.error("The generated HTML has no visible body content. The build is incomplete; ask Forge to repair the page before publishing.")
        else:
            st.components.v1.html(preview_html, height=700, scrolling=True)


# ─── TAB 3 : EDITOR ──────────────────────────
with main_tabs[2]:
    files = vfs.list_files()
    if not files:
        st.info("No files yet.")
    else:
        sel = st.selectbox(
            "File", files,
            index=files.index(st.session_state["selected_file"])
            if st.session_state["selected_file"] in files else 0,
            key="editor_sel",
        )
        st.session_state["selected_file"] = sel

        content = vfs.read(sel) or ""
        edited = st.text_area(f"Editing: `{sel}`", value=content,
                              height=520, key=f"ed_{sel}")

        cs, cr = st.columns(2)
        with cs:
            if st.button("💾 Save", use_container_width=True):
                vfs.write(sel, edited)
                h = vfs.get_entry_html()
                if h:
                    active_proj()["last_preview_html"] = vfs.inject_css_js(h)
                persist_projects()
                st.success("Saved!")
                st.rerun()
        with cr:
            if st.button("↩ Revert", use_container_width=True):
                st.rerun()

        st.divider()
        st.markdown("**New file**")
        new_path = st.text_input("Path (e.g. components/modal.js)", key="new_fp")
        if st.button("➕ Create") and new_path.strip():
            vfs.write(new_path.strip(), "")
            st.session_state["selected_file"] = new_path.strip()
            persist_projects()
            st.rerun()


# ─── TAB 4 : GITHUB ──────────────────────────
with main_tabs[3]:
    st.markdown("### 🐙 GitHub Sync")
    st.caption("Push to GitHub and optionally host free on GitHub Pages.")

    gh_token = os.getenv("GITHUB_TOKEN", "")
    if not gh_token:
        st.caption("GitHub export is ready when GITHUB_TOKEN is configured in the app's hosting secrets. No token is entered or displayed in Forge.")
    if gh_token:
        try:
            _gh_check = GitHubClient(gh_token)
            gh_user = _gh_check.whoami()
            st.markdown(f'<span class="gh-badge">✓ @{gh_user}</span>', unsafe_allow_html=True)
        except Exception:
            st.markdown(
                '<span style="color:#f87171;font-family:IBM Plex Mono,monospace;font-size:12px;">'
                '✗ Invalid token</span>', unsafe_allow_html=True,
            )
            gh_user = None
    else:
        gh_user = None

    st.divider()

    cr, cb = st.columns([3, 2])
    with cr:
        gh_repo_in = st.text_input(
            "Repository name",
            value=active_proj().get("github_repo", ""),
            placeholder="my-forge-app",
        )
        if gh_repo_in != active_proj().get("github_repo", ""):
            active_proj()["github_repo"] = gh_repo_in

    with cb:
        gh_branch_in = st.text_input(
            "Branch",
            value=active_proj().get("github_branch", "main"),
            placeholder="main",
        )
        if gh_branch_in != active_proj().get("github_branch", "main"):
            active_proj()["github_branch"] = gh_branch_in

    cp, cpages = st.columns(2)
    with cp:
        gh_private = st.checkbox("Private repo", value=False)
    with cpages:
        gh_pages_on = st.checkbox("Enable GitHub Pages", value=True)

    cpr, ccm = st.columns(2)
    with cpr:
        gh_pr = st.checkbox("Open Pull Request", value=False)
    with ccm:
        gh_msg = st.text_input("Commit message", value="⚡ Forge AI — update")

    st.divider()

    push_btn = st.button(
        "🚀 Push to GitHub", type="primary",
        use_container_width=True,
        disabled=not (gh_token and gh_repo_in and vfs.list_files()),
    )
    if not gh_token:    st.caption("↑ Configure GITHUB_TOKEN in hosting secrets to enable secure GitHub export.")
    elif not gh_repo_in: st.caption("↑ Enter a repository name.")
    elif not vfs.list_files(): st.caption("↑ Build something first.")

    if push_btn and gh_token and gh_repo_in and vfs.list_files():
        gh_log_lines: list[str] = []
        with st.spinner("Syncing with GitHub…"):
            try:
                _gh2 = GitHubClient(gh_token)
                owner = _gh2.whoami()
                repo_name = gh_repo_in.strip().split("/")[-1]
                target = gh_branch_in.strip() or "main"
                pr_to = None
                if gh_pr and target == "main":
                    target = "forge-ai"
                    pr_to = "main"
                elif gh_pr:
                    pr_to = gh_branch_in.strip()

                push_res = _gh2.push_files(
                    owner=owner, repo=repo_name, files=dict(vfs.files),
                    branch=target, commit_msg=gh_msg or "⚡ Forge AI — update",
                    create_pr_to=pr_to, enable_pages=gh_pages_on,
                    private=gh_private,
                    log_fn=lambda m: gh_log_lines.append(m),
                )
                active_proj()["github_repo"] = repo_name
                active_proj()["github_branch"] = target
                active_proj()["github_last_push"] = push_res
                if push_res.get("pages_url"):
                    active_proj()["github_pages_url"] = push_res["pages_url"]
                st.session_state["gh_log"] = gh_log_lines
                persist_projects()
            except Exception as e:
                gh_log_lines.append(f"✗ {e}")
                st.session_state["gh_log"] = gh_log_lines
                st.error(f"Push failed: {e}")
        st.rerun()

    # Results
    last_push = active_proj().get("github_last_push")
    if last_push:
        st.markdown('<div class="gh-card">', unsafe_allow_html=True)
        st.markdown("**Last sync**")
        changed = last_push.get("changed", 0)
        skipped = last_push.get("skipped", 0)
        st.markdown(
            f'<span class="gh-badge">✓ {changed} file{"s" if changed!=1 else ""} pushed</span>'
            f'<span class="gh-badge-purple">⊘ {skipped} unchanged</span>',
            unsafe_allow_html=True,
        )
        repo_url = last_push.get("repo_url", "")
        branch   = last_push.get("branch", "")
        pages    = last_push.get("pages_url", "")
        pr_url   = last_push.get("pr_url", "")
        for link_html in [
            (repo_url and f'<a href="{repo_url}/tree/{branch}" target="_blank" style="color:#a78bfa;">📁 {repo_url.replace("https://github.com/","")}/{branch}</a>'),
            (pr_url   and f'<a href="{pr_url}" target="_blank" style="color:#f9a8d4;">📬 Pull Request</a>'),
            (pages    and f'<a href="{pages}" target="_blank" style="color:#56d364;">🌐 {pages}</a>'),
        ]:
            if link_html:
                st.markdown(link_html, unsafe_allow_html=True)
        st.markdown("</div>", unsafe_allow_html=True)

    if st.session_state.get("gh_log"):
        with st.expander("Push log", expanded=True):
            st.markdown(
                '<div class="build-log">'
                + "<br>".join("› " + html_lib.escape(str(line)) for line in st.session_state["gh_log"])
                + "</div>",
                unsafe_allow_html=True,
            )

    with st.expander("🔐 Secure deployment setup"):
        st.markdown("""
Add these secrets in your Streamlit hosting settings (do not paste them into chat or project files):
- `GITHUB_TOKEN`: GitHub access with repository Contents read/write, Pages read/write, and Pull requests read/write if using PRs.
- `NETLIFY_AUTH_TOKEN`: Netlify personal access token for publishing.

Forge reads these only on the server. The token entry boxes have been removed from the interface.
        """)


# ─── TAB 5 : HISTORY ─────────────────────────
with main_tabs[4]:
    history = active_proj()["history"]
    if not history:
        st.info("No conversation history yet.")
    else:
        for entry in reversed(history):
            role  = entry["role"]
            text  = entry["text"]
            icon  = "🧑" if role == "user" else "⚡"
            color = "#2a2a3e" if role == "user" else "#1a1a2e"
            align = "right" if role == "user" else "left"
            st.markdown(
                f'<div style="background:{color};border-radius:8px;padding:10px 14px;'
                f'margin:6px 0;font-family:IBM Plex Mono,monospace;font-size:13px;'
                f'color:#e8e6e3;text-align:{align};">'
                f'{icon}&nbsp;&nbsp;{html_lib.escape(str(text))}</div>',
                unsafe_allow_html=True,
            )
