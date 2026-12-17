"""Local-only server: serves the site and answers AI requests with Claude, Codex, or Antigravity
(picked on the Settings page). When ~/.claude/settings.json points ANTHROPIC_BASE_URL at an API proxy
(e.g. CLIProxyAPI) that has a login for Claude or Codex, it calls the proxy directly over HTTP; otherwise
it runs the `claude` or `codex` CLI. Antigravity runs through the `agy acp` CLI using the accounts signed
in to T3 Code (~/.t3/userdata/providers/antigravity) or a standalone `agy` login.

Run from anywhere:  py site/server.py   then open http://localhost:8000/site/
"""
import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import notes_store  # saves progress to Documents/python notes (or the folder picked on the Settings page)

ROOT = Path(__file__).resolve().parent.parent  # the repo folder, so pages live under /site/
SETTINGS = Path(__file__).with_name("settings.local.json")  # this computer's choices; kept out of git
PORT = 8000
MAX_CHARS = 8000
MAX_BODY = 20_000_000  # a full sync, or a chat message with a few pictures
TIMEOUT_S = 300  # max effort on a big model can take a few minutes
# Only these values ever reach the command line; "" means "use the CLI's default".
# Models offered by your CLI tool (the proxy in ~/.claude/settings.json) or by Codex are allowed too, see model_options().
CLAUDE_MODELS = [("haiku", "Haiku 5.5 (fastest)"), ("sonnet", "Sonnet 5.5"), ("opus", "Opus 5.5"), ("fable", "Fable 5.2 (most capable)")]
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
MAX_IMAGES = 4
MAX_IMAGE_B64 = 6_000_000
EFFORTS = {"", "low", "medium", "high", "xhigh", "max"}
CLAUDE = shutil.which("claude")
CODEX = shutil.which("codex")
T3_DIR = Path.home() / ".t3" / "userdata"


def find_agy() -> str:
    found = shutil.which("agy")
    if found:
        return found
    if os.name == "nt":
        cand = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
        if cand.is_file():
            return str(cand)
    return ""


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def discover_antigravity_profiles() -> dict:
    """Discover Antigravity accounts configured in T3 Code (~/.t3/userdata/settings.json).
    Each T3 Code account lives in ~/.t3/userdata/providers/antigravity/<sha256(id)>/antigravity-acp.
    Falls back to a single standalone `agy` profile (~/.gemini) when T3 Code has none."""
    profiles = {}
    instances = read_json(T3_DIR / "settings.json").get("providerInstances")
    if isinstance(instances, dict):
        for pid, cfg in instances.items():
            if not isinstance(cfg, dict) or cfg.get("driver") != "antigravity" or cfg.get("enabled") is False:
                continue
            if pid in ("claude", "codex") or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", str(pid)):
                continue
            digest = hashlib.sha256(pid.encode("utf-8")).hexdigest()
            profiles[pid] = {
                "id": pid,
                "label": str(cfg.get("displayName") or pid),
                "gemini_dir": T3_DIR / "providers" / "antigravity" / digest,
                "app_data_dir": "antigravity-acp",
                "source": "t3",
            }
    if not profiles:
        gemini_dir = Path.home() / ".gemini"
        app_data = "antigravity-acp" if (gemini_dir / "antigravity-acp" / "antigravity-oauth-token").is_file() else "antigravity-cli"
        profiles["antigravity"] = {
            "id": "antigravity",
            "label": "Antigravity",
            "gemini_dir": gemini_dir,
            "app_data_dir": app_data,
            "source": "standalone",
        }
    return profiles


AGY = find_agy()
AGY_PROFILES = discover_antigravity_profiles()
AGY_MODELS_FILE = Path(__file__).with_name("antigravity_models.local.json")
AGY_CACHE_LOCK = threading.Lock()
_agy_models_cache = {}  # pid -> (fetched_at, [(id, label), ...])
_agy_refreshing = set()
AGY_EFFORT_FALLBACKS = {
    "max": ("xhigh", "high", "medium", "low"),
    "xhigh": ("xhigh", "high", "medium", "low"),
    "high": ("high", "medium", "low"),
    "medium": ("medium", "low", "high"),
    "low": ("low", "medium"),
}
PROVIDERS = {"claude": "Claude Code", "codex": "Codex", **{k: v["label"] for k, v in AGY_PROFILES.items()}}
provider = "claude"  # which CLI answers; picked on the Settings page
CODEX_SCAN = Path(__file__).with_name("codex_models.local.json")  # which Codex models this account can run
# Phrases Codex uses when an account may not use a model (e.g. "...is not supported when using Codex with a ChatGPT account").
UNAVAILABLE = ("not supported", "not available", "does not have access", "do not have access", "does not exist",
               "model_not_found", "unknown provider", "no auth available")
SCAN_LOCK = threading.Lock()
scanning = threading.Event()
IMAGE_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}
# The AI CLIs run in this empty folder, always the same one. Run from the project folder, Claude Code adds its
# memory notes for that folder (~400 extra tokens a call); a new folder each time changes the prompt, so the
# prompt cache never gets reused. Measured: a repeat hint here reads its whole prompt from cache.
AI_DIR = Path(tempfile.gettempdir()) / "vertical-world-ai"
# Codex is a full coding agent (~15k tokens of instructions and tool definitions a call). The tutor needs none of
# its tools, so these drop to ~5.5k. Written as -c settings: unknown ones are ignored, unlike --disable,
# so another Codex version can't break the helper.
CODEX_LEAN = [f"features.{f}=false" for f in (
    "shell_tool", "unified_exec", "apps", "browser_use", "computer_use", "image_generation", "multi_agent", "plugins",
    "goals", "skill_search", "tool_suggest", "sleep_tool", "view_image", "hooks", "in_app_browser")] + ["web_search=disabled"]
CODEX_BASE = "You answer questions for a Python practice website. You have no tools. Reply in plain text."

SYSTEM = (
    "You are a patient Python tutor inside a practice website. The student is a beginner. "
    "Never write the full Python solution. Give short, concrete feedback in plain text "
    "(no markdown headings), under 150 words. Use simple words."
)

# The chat helper (the gem on the practice page) may write code: the student asks it to add functions.
CHAT_SYSTEM = (
    "You are the helper inside a Python practice website. The student is a beginner preparing for a school exam. "
    "You can see the current problem, the student's code and the conversation so far. Answer the latest message. "
    "Be short and concrete, use simple words, no headings. When the student asks for a function or other code, "
    "give it in one ```python block that can be pasted into their file as is, then explain it in a few lines. "
    "Follow the problem's exact output format. If they ask for the complete solution to the current problem, "
    "give it, but walk through each step so they learn it. Otherwise prefer the smallest piece of code that helps."
)
SYSTEMS = {"chat": CHAT_SYSTEM}
LIMITS = {"chat": 20000}  # a conversation needs more room than one question

PROMPTS = {
    "chat": "PROBLEM:\n{problem}\n\nCONVERSATION (latest message last):\n{text}",
    "pseudo": "Here is a practice problem and the student's pseudocode plan.\n"
              "Say whether the plan would solve the problem, point out any missing step or edge case, "
              "and suggest which Python features to use for each step.\n\nPROBLEM:\n{problem}\n\nPSEUDOCODE:\n{text}",
    "hint": "Give one small hint (not the answer) for this problem, based on the student's current code.\n\n"
            "PROBLEM:\n{problem}\n\nCODE:\n{text}",
    "explain": "The student's code failed. Explain in plain words why it failed and what to look at, "
               "without giving the fixed code.\n\nPROBLEM:\n{problem}\n\nCODE AND RESULT:\n{text}",
}


def claude_env() -> dict:
    """Your Claude Code settings' env block (e.g. ANTHROPIC_BASE_URL pointing at your CLI tool proxy).
    We skip user settings below (to keep your hooks/plugins out), so pass these through ourselves."""
    try:
        env = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8")).get("env", {})
    except (OSError, ValueError):
        env = {}
    return {k: str(v) for k, v in env.items() if k.startswith("ANTHROPIC_")}


def proxy() -> tuple:
    """(base URL, key) of your API proxy (e.g. CLIProxyAPI), from ANTHROPIC_BASE_URL in ~/.claude/settings.json."""
    env = {**os.environ, **claude_env()}
    return env.get("ANTHROPIC_BASE_URL", "").rstrip("/"), env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY", "")


_models_cache = (0.0, [])


def proxy_models() -> list:
    """Model ids your API proxy offers (cached for 5 minutes). Empty when there's no proxy or it's not running."""
    global _models_cache
    if time.time() - _models_cache[0] < 300:
        return _models_cache[1]
    base, key = proxy()
    ids = []
    if base:
        try:  # OpenAI-style request: lists every logged-in provider's models, not only Claude's
            req = urllib.request.Request(base + "/v1/models", headers={"Authorization": f"Bearer {key}", "x-api-key": key})
            with urllib.request.urlopen(req, timeout=4) as res:
                data = json.load(res)
            ids = sorted({m["id"] for m in data.get("data", []) if MODEL_RE.match(str(m.get("id", "")))}, reverse=True)
        except (OSError, ValueError, KeyError, AttributeError):
            ids = []
    _models_cache = (time.time(), ids)
    return ids


def is_antigravity(name: str = "") -> bool:
    return (name or provider) in AGY_PROFILES


def antigravity_signed_in(pid: str) -> bool:
    prof = AGY_PROFILES.get(pid)
    if not prof:
        return False
    if prof["source"] == "t3":
        return (prof["gemini_dir"] / prof["app_data_dir"] / "antigravity-oauth-token").is_file()
    return any((prof["gemini_dir"] / sub / "antigravity-oauth-token").is_file()
               for sub in ("antigravity-acp", "antigravity-cli"))


def antigravity_ready(pid: str) -> bool:
    prof = AGY_PROFILES.get(pid)
    if not prof or not AGY:
        return False
    return antigravity_signed_in(pid) if prof["source"] == "t3" else True


def proxy_family(name: str) -> list:
    """The proxy's models for one tool: Claude models for Claude Code, GPT chat models for Codex."""
    if is_antigravity(name):
        return []
    if name == "claude":
        return [m for m in proxy_models() if m.startswith("claude-")]
    models = codex_cache().get("models")
    hidden = {m.get("slug") for m in models if isinstance(m, dict) and m.get("visibility") != "list"} if isinstance(models, list) else set()
    # Image generators can't answer questions; models Codex itself hides (like its reviewer) aren't for chatting.
    return [m for m in proxy_models() if m.startswith("gpt-") and not m.startswith("gpt-image") and m not in hidden]


def via_proxy(name: str = "") -> bool:
    """Ask the proxy directly over HTTP (no CLI) when it has a login for that tool."""
    return bool(proxy_family(name or provider))


def route() -> str:
    if is_antigravity():
        prof = AGY_PROFILES[provider]
        if prof["source"] == "t3":
            return f"Antigravity CLI via ACP (your T3 Code '{prof['label']}' login)"
        return "Antigravity CLI via ACP (your Google login)"
    host = proxy()[0].split("//")[-1]
    if via_proxy():
        return f"{PROVIDERS[provider]} models through your API proxy ({host}), no CLI"
    if provider == "codex":
        return "Codex CLI (your ChatGPT / OpenAI login)"
    return "Claude Code CLI (your Claude login)"


def route_name() -> str:
    """Short label for the helper panel."""
    return PROVIDERS[provider] + (" · API proxy" if via_proxy() else "")


def route_hint() -> str:
    """Why a tool isn't going through the proxy, when there is one."""
    if is_antigravity():
        return ""
    if proxy()[0] and not via_proxy():
        if not proxy_models():
            return "Your API proxy isn't answering, so the CLI is used. Start the proxy, then reload."
        if provider == "codex":
            return ("Your API proxy has no Codex login, so the codex CLI is used. To send Codex through the proxy, "
                    "run the proxy once with -codex-login (CLIProxyAPI: cli-proxy-api -codex-login), then reload.")
    return ""


def codex_cache() -> dict:
    """Codex's own model list (written by the codex CLI once it has run signed in), best model first."""
    return read_json(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json")


def codex_models() -> list:
    """Every Codex model on the current route, best first. A free account may not be allowed to run all of them:
    see usable_codex_models()."""
    models = codex_cache().get("models")
    cached = [m for m in models if isinstance(m, dict)] if isinstance(models, list) else []
    names = {m.get("slug"): str(m.get("display_name") or m.get("slug")) for m in cached}
    if via_proxy("codex"):
        rank = {m.get("slug"): i for i, m in enumerate(cached)}  # Codex's own order where it knows the model
        ids = sorted(proxy_family("codex"), key=lambda m: (rank.get(m, len(rank)), m))
        return [(m, names.get(m, m)) for m in ids]
    return [(m["slug"], names[m["slug"]]) for m in cached
            if m.get("visibility") == "list" and MODEL_RE.match(str(m.get("slug", "")))]


def scan_identity() -> str:
    """Whose models a scan describes: the proxy, or the account the codex CLI is signed in to."""
    return f"proxy {proxy()[0]}" if via_proxy("codex") else str(codex_cache().get("identity") or "")


def current_scan() -> dict:
    """The last scan, if it was for the account and model list there is now."""
    scan = read_json(CODEX_SCAN)
    listed = [m for m, _ in codex_models()]
    fresh = listed and scan_identity() and scan.get("identity") == scan_identity() and scan.get("checked") == listed
    return scan if fresh else {}


def usable_codex_models() -> list:
    """The listed models this account can run (all of them until the first scan finishes)."""
    scan = current_scan()
    return [(m, label) for m, label in codex_models() if not scan or m in scan["usable"]]


def scan_codex(force: bool = False):
    """In the background, send each listed model a tiny prompt and keep the ones that answer.
    Free ChatGPT accounts get only some models (e.g. Luna); paid plans get more. Rescans when the account,
    the route or the model list changes, or when asked from the Settings page."""
    with SCAN_LOCK:
        if not (CODEX or via_proxy("codex")) or scanning.is_set() or (current_scan() and not force):
            return
        scanning.set()

    def probe(model):
        try:
            ask_codex("Reply with the word OK.", model, "low", "", timeout=120)
        except RuntimeError as e:
            return not any(p in str(e).lower() for p in UNAVAILABLE)  # other errors (offline, limits): keep it listed
        except subprocess.TimeoutExpired:
            return True
        return True

    def work():
        try:
            if not codex_models() and CODEX:
                probe("")  # the codex CLI writes its model cache on its first run
            listed = [m for m, _ in codex_models()]
            with ThreadPoolExecutor(4) as pool:
                ok = list(pool.map(probe, listed))
            usable = [m for m, good in zip(listed, ok) if good]
            CODEX_SCAN.write_text(json.dumps({"identity": scan_identity(), "checked": listed,
                                              "usable": usable or listed, "scanned_at": time.time()}, indent=2), encoding="utf-8")
        finally:
            scanning.clear()

    threading.Thread(target=work, daemon=True).start()


def model_options() -> list:
    """(id, label) pairs for the model picker of the active provider; "" (the default) is always allowed too."""
    if is_antigravity():
        return antigravity_models(provider)
    if provider == "codex":
        scan_codex()  # no-op while a scan runs or the last one still matches
        return usable_codex_models()
    return CLAUDE_MODELS + [(m, f"{m} (API proxy)") for m in proxy_family("claude")]


def allowed_models() -> set:
    return {""} | {m for m, _ in model_options()}


def ask(prompt: str, model: str = "", effort: str = "", system: str = SYSTEM, images=()) -> str:
    if is_antigravity():
        return ask_antigravity_acp(provider, prompt, model, effort, system, images)
    return (ask_codex if provider == "codex" else ask_claude)(prompt, model, effort, system, images)


def _extract_agy_models(session_result: dict) -> list:
    """Extract (model_id, display_name) pairs from an ACP session/new result."""
    for opt in session_result.get("configOptions") or []:
        if isinstance(opt, dict) and opt.get("id") == "model" and isinstance(opt.get("options"), list):
            out = []
            for item in opt["options"]:
                val = str(item.get("value", ""))
                if MODEL_RE.match(val):
                    out.append((val, str(item.get("name") or val)))
            if out:
                return out
    avail = (session_result.get("models") or {}).get("availableModels") or []
    return [(str(m["modelId"]), str(m.get("name") or m["modelId"]))
            for m in avail if isinstance(m, dict) and MODEL_RE.match(str(m.get("modelId", "")))]


def _save_agy_models(pid: str, models: list) -> None:
    if not models:
        return
    now = time.time()
    with AGY_CACHE_LOCK:
        _agy_models_cache[pid] = (now, models)
        disk = read_json(AGY_MODELS_FILE)
        disk[pid] = {"models": [list(m) for m in models], "fetched_at": now}
        try:
            AGY_MODELS_FILE.write_text(json.dumps(disk, indent=2), encoding="utf-8")
        except OSError:
            pass


def _agy_env(profile: dict) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ANTIGRAVITY_", "T3_", "T3CODE_", "AGY_")) and k != "GEMINI_HOME"}
    env["GEMINI_HOME"] = str(profile["gemini_dir"])
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    if profile["source"] == "t3":
        env["AGY_ACP_FORCE_FILE_STORAGE"] = "1"
    return env


def _run_agy_acp(profile: dict, handler, timeout=TIMEOUT_S):
    """Run one short-lived `agy acp` stdio JSON-RPC session against a specific profile."""
    if not AGY:
        raise RuntimeError("Antigravity CLI (agy) not found on PATH. Install it or check `agy --version`.")
    AI_DIR.mkdir(exist_ok=True)
    cmd = [
        AGY, "acp",
        "--gemini-dir", str(profile["gemini_dir"]),
        "--app-data-dir", profile["app_data_dir"],
        "--disable-telemetry",
        "--include-default-customizations=false",
    ]
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", env=_agy_env(profile), cwd=AI_DIR,
    )
    stderr_chunks = []

    def drain_stderr():
        try:
            for line in proc.stderr:
                stderr_chunks.append(line)
                if len(stderr_chunks) > 80:
                    del stderr_chunks[:40]
        except OSError:
            pass

    threading.Thread(target=drain_stderr, daemon=True).start()
    timed_out = threading.Event()

    def on_timeout():
        timed_out.set()
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout, on_timeout)
    timer.daemon = True
    timer.start()
    next_id = 0

    def send(msg: dict):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def rpc(method: str, params: dict):
        nonlocal next_id
        next_id += 1
        req_id = next_id
        send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        text_chunks = []
        while True:
            line = proc.stdout.readline()
            if not line:
                if timed_out.is_set():
                    raise subprocess.TimeoutExpired(cmd, timeout)
                err = "".join(stderr_chunks).strip()[-500:]
                raise RuntimeError(err or "Antigravity CLI exited unexpectedly.")
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            # Handle server-to-client requests (e.g. tool permissions) so the agent never blocks waiting for tools.
            if "method" in obj and "id" in obj:
                if obj["method"] == "session/request_permission":
                    send({"jsonrpc": "2.0", "id": obj["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                else:
                    send({"jsonrpc": "2.0", "id": obj["id"], "error": {"code": -32601, "message": "Method not supported"}})
                continue
            if obj.get("id") == req_id:
                if "error" in obj:
                    err = obj["error"]
                    msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    if "authentication required" in msg.lower():
                        where = f"T3 Code ({profile['label']})" if profile["source"] == "t3" else "`agy acp --login`"
                        raise RuntimeError(f"Antigravity ({profile['label']}) is not signed in. Sign in via {where} and try again.")
                    raise RuntimeError(f"Antigravity error: {msg[:500]}")
                return obj.get("result") or {}, text_chunks
            if obj.get("method") == "session/update":
                upd = (obj.get("params") or {}).get("update") or {}
                if upd.get("sessionUpdate") == "agent_message_chunk":
                    content = upd.get("content") or {}
                    if content.get("type") == "text":
                        text_chunks.append(str(content.get("text", "")))

    try:
        rpc("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        return handler(rpc)
    finally:
        timer.cancel()
        try:
            proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def _fetch_agy_models(pid: str) -> list:
    prof = AGY_PROFILES.get(pid)
    if not prof or not antigravity_ready(pid):
        return []

    def work(rpc):
        sess, _ = rpc("session/new", {"cwd": str(AI_DIR), "mcpServers": []})
        sid = sess.get("sessionId")
        models = _extract_agy_models(sess)
        if sid:
            try:
                rpc("session/close", {"sessionId": sid})
            except RuntimeError:
                pass
        return models

    try:
        models = _run_agy_acp(prof, work, timeout=30)
    except (RuntimeError, subprocess.TimeoutExpired, OSError):
        return []
    _save_agy_models(pid, models)
    return models


def antigravity_models(pid: str, force: bool = False) -> list:
    """Models offered by an Antigravity account (cached for 10 minutes in memory and antigravity_models.local.json)."""
    if not antigravity_ready(pid):
        return []
    now = time.time()
    with AGY_CACHE_LOCK:
        cached = _agy_models_cache.get(pid)
        if not cached:
            entry = read_json(AGY_MODELS_FILE).get(pid)
            if isinstance(entry, dict) and isinstance(entry.get("models"), list):
                pairs = [(str(m[0]), str(m[1])) for m in entry["models"] if isinstance(m, list) and len(m) == 2]
                if pairs:
                    cached = (float(entry.get("fetched_at", 0)), pairs)
                    _agy_models_cache[pid] = cached
        if cached and not force and now - cached[0] < 600:
            return cached[1]
        if cached and not force:
            # Return the last known list immediately and refresh quietly in the background.
            if pid not in _agy_refreshing:
                _agy_refreshing.add(pid)
                def bg():
                    try:
                        _fetch_agy_models(pid)
                    finally:
                        with AGY_CACHE_LOCK:
                            _agy_refreshing.discard(pid)
                threading.Thread(target=bg, daemon=True).start()
            return cached[1]
    return _fetch_agy_models(pid) or (cached[1] if cached else [])


def _pick_agy_thought_level(config_options: list, effort: str) -> str:
    if not effort:
        return ""
    for opt in config_options or []:
        if isinstance(opt, dict) and opt.get("id") == "thought_level" and isinstance(opt.get("options"), list):
            avail = [str(o.get("value", "")) for o in opt["options"] if isinstance(o, dict)]
            for candidate in AGY_EFFORT_FALLBACKS.get(effort, (effort,)):
                if candidate in avail:
                    return candidate
            return ""
    return ""


def ask_antigravity_acp(pid: str, prompt: str, model: str = "", effort: str = "", system: str = SYSTEM, images=(), timeout=TIMEOUT_S) -> str:
    prof = AGY_PROFILES[pid]
    if not antigravity_ready(pid):
        raise RuntimeError(f"Antigravity ({prof['label']}) is not ready. Check that `agy` is installed and signed in.")
    sys_text = (f"{system}\n\nImportant: Do not call any tools, do not read or edit files, "
                "and do not run commands. Reply directly in text.")

    def work(rpc):
        sess, _ = rpc("session/new", {
            "cwd": str(AI_DIR),
            "mcpServers": [],
            "_meta": {"antigravity": {"systemPrompt": {"append": sys_text}}},
        })
        sid = sess.get("sessionId")
        if not sid:
            raise RuntimeError("Antigravity did not return a session ID.")
        models = _extract_agy_models(sess)
        if models:
            _save_agy_models(pid, models)
        config_options = sess.get("configOptions") or []
        try:
            if model:
                res, _ = rpc("session/set_config_option", {"sessionId": sid, "configId": "model", "value": model})
                if isinstance(res.get("configOptions"), list):
                    config_options = res["configOptions"]
            level = _pick_agy_thought_level(config_options, effort)
            if level:
                rpc("session/set_config_option", {"sessionId": sid, "configId": "thought_level", "value": level})
            blocks = [{"type": "image", "mimeType": i["media_type"], "data": i["data"]} for i in images]
            blocks.append({"type": "text", "text": prompt})
            _, chunks = rpc("session/prompt", {"sessionId": sid, "prompt": blocks})
            reply = "".join(chunks).strip()
            if not reply:
                raise RuntimeError("Antigravity exited without an answer.")
            return reply
        finally:
            try:
                rpc("session/close", {"sessionId": sid})
            except (RuntimeError, subprocess.TimeoutExpired, OSError):
                pass

    return _run_agy_acp(prof, work, timeout=timeout)


def ask_codex(prompt: str, model: str = "", effort: str = "", system: str = SYSTEM, images=(), timeout=TIMEOUT_S) -> str:
    if not model:
        scan = current_scan()
        model = scan["usable"][0] if scan else ""  # "Default" = the best model this account can run, not one it can't
    if via_proxy("codex"):
        return ask_openai_api(prompt, model or codex_models()[0][0], effort, system, images, timeout)
    return ask_codex_cli(prompt, model, effort, system, images, timeout)


def ask_claude(prompt: str, model: str = "", effort: str = "", system: str = SYSTEM, images=()) -> str:
    if via_proxy("claude"):
        return ask_anthropic_api(prompt, model, effort, system, images)
    return ask_claude_cli(prompt, model, effort, system, images)


def proxy_post(path: str, body: dict, headers: dict, timeout=TIMEOUT_S) -> dict:
    base, _ = proxy()
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.load(res)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            err = json.loads(raw).get("error", raw)
            raw = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        except (ValueError, AttributeError):
            pass
        raise RuntimeError(f"API proxy error {e.code}: {raw[:500]}") from None
    except (OSError, ValueError) as e:  # proxy stopped, or timed out
        raise RuntimeError(f"Could not reach your API proxy ({e}).") from None


def claude_model_id(model: str) -> str:
    """haiku/sonnet/opus/fable -> the newest matching model the proxy has (e.g. claude-sonnet-5-5)."""
    ids = proxy_family("claude")
    if model in ids:
        return model
    alias = model or "sonnet"
    versions = [(tuple(int(n) for n in m.split("-")[2:]), m) for m in ids
                if re.fullmatch(rf"claude-{alias}-\d+(-\d)?", m)]  # skips dated ids like claude-sonnet-4-20250514
    if not versions:
        raise RuntimeError(f"Your API proxy has no {alias} model. Pick another one.")
    return max(versions)[1]


def ask_anthropic_api(prompt, model, effort, system, images) -> str:
    """One Messages API call through the proxy: just the tutor's prompt, no agent around it."""
    _, key = proxy()
    content = [{"type": "image", "source": {"type": "base64", "media_type": i["media_type"], "data": i["data"]}} for i in images]
    content.append({"type": "text", "text": prompt})
    body = {"model": claude_model_id(model), "max_tokens": 16000, "system": system,
            "messages": [{"role": "user", "content": content}]}
    if effort:
        body["output_config"] = {"effort": effort}
    data = proxy_post("/v1/messages", body, {"x-api-key": key, "Authorization": f"Bearer {key}", "anthropic-version": "2023-06-01"})
    reply = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
    if not reply:
        raise RuntimeError("The API proxy answered without any text.")
    return reply


def ask_openai_api(prompt, model, effort, system, images, timeout=TIMEOUT_S) -> str:
    """One Chat Completions call through the proxy for Codex (GPT) models."""
    _, key = proxy()
    content = [{"type": "text", "text": prompt}] + [
        {"type": "image_url", "image_url": {"url": f"data:{i['media_type']};base64,{i['data']}"}} for i in images]
    body = {"model": model, "messages": [{"role": "system", "content": system or "Reply briefly."},
                                         {"role": "user", "content": content}]}
    if effort:
        body["reasoning_effort"] = effort
    data = proxy_post("/v1/chat/completions", body, {"Authorization": f"Bearer {key}"}, timeout)
    try:
        reply = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        reply = ""
    if isinstance(reply, list):
        reply = "".join(part.get("text", "") for part in reply if isinstance(part, dict))
    if not str(reply or "").strip():
        raise RuntimeError("The API proxy answered without any text.")
    return str(reply).strip()


def ask_codex_cli(prompt, model, effort, system, images, timeout=TIMEOUT_S) -> str:
    if not CODEX:
        raise RuntimeError("Codex CLI not found on PATH. Install it or check `codex --version`.")
    AI_DIR.mkdir(exist_ok=True)
    base = AI_DIR / "codex-instructions.md"  # replaces Codex's long coding-agent instructions
    if not base.exists() or base.read_text(encoding="utf-8") != CODEX_BASE:
        base.write_text(CODEX_BASE, encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:  # this call's answer file and pictures
        work = Path(tmp)
        answer = work / "answer.txt"
        # Your Codex config (hooks, MCP servers, notify) stays out; auth still comes from ~/.codex.
        # Read-only sandbox in an empty folder, so the agent can't change anything.
        cmd = [CODEX, "exec", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules",
               "--sandbox", "read-only", "--cd", str(AI_DIR), "--color", "never", "--output-last-message", str(answer),
               "--config", f"model_instructions_file={base.as_posix()}"]
        for setting in CODEX_LEAN:
            cmd += ["--config", setting]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--config", f"model_reasoning_effort={effort}"]  # no quotes: Windows runs codex.cmd through cmd.exe
        for n, image in enumerate(images):
            path = work / f"picture{n}{IMAGE_EXT[image['media_type']]}"
            path.write_bytes(base64.b64decode(image["data"]))
            cmd += ["--image", str(path)]
        # No positional prompt: codex reads it from stdin. The tutor's own instructions lead the prompt, so they
        # still apply if a Codex version ignores model_instructions_file.
        out = subprocess.run(cmd, input=f"{system}\n\n{prompt}", capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=timeout, cwd=AI_DIR)
        reply = answer.read_text(encoding="utf-8").strip() if answer.exists() else ""
    if out.returncode or not reply:
        raise RuntimeError(out.stderr.strip()[-500:] or "Codex exited without an answer.")
    return reply


def ask_claude_cli(prompt, model, effort, system, images) -> str:
    if not CLAUDE:
        raise RuntimeError("Claude Code CLI not found on PATH. Install it or check `claude --version`.")
    # Skip user settings/plugins/MCP so your own Claude Code hooks don't change the tutor's behaviour.
    # stream-json input lets the message carry pictures next to the text.
    cmd = [CLAUDE, "-p", "--tools", "", "--system-prompt", system,
           "--no-session-persistence", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--setting-sources", "project", "--strict-mcp-config", "--disable-slash-commands"]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    content = [{"type": "image", "source": {"type": "base64", "media_type": i["media_type"], "data": i["data"]}} for i in images]
    content.append({"type": "text", "text": prompt})
    message = json.dumps({"type": "user", "message": {"role": "user", "content": content}})
    AI_DIR.mkdir(exist_ok=True)
    out = subprocess.run(cmd, input=message + "\n", capture_output=True, text=True, encoding="utf-8",
                         timeout=TIMEOUT_S, env={**os.environ, **claude_env()}, cwd=AI_DIR)
    for line in reversed(out.stdout.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            if event.get("is_error"):
                raise RuntimeError(str(event.get("result") or "Claude Code reported an error."))
            return str(event.get("result", "")).strip()
    raise RuntimeError(out.stderr.strip()[-500:] or "Claude CLI exited without an answer.")


def read_settings() -> dict:
    try:
        data = json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_setting(key: str, value):
    """Store one choice; None drops it (back to the default)."""
    data = read_settings()
    if value is None:
        data.pop(key, None)
    else:
        data[key] = value
    if data:
        SETTINGS.write_text(json.dumps(data, indent=2), encoding="utf-8")
    else:
        SETTINGS.unlink(missing_ok=True)


def load_settings():
    global provider
    data = read_settings()
    if data.get("folder"):
        notes_store.DATA = Path(data["folder"])
    if data.get("ai") in PROVIDERS:
        provider = data["ai"]


def set_provider(raw) -> None:
    global provider
    if raw not in PROVIDERS:
        raise ValueError("unknown AI tool")
    provider = raw
    save_setting("ai", None if raw == "claude" else raw)


def set_folder(raw) -> None:
    """Switch the save folder. Copies your saved work over when the new folder is empty, so history comes along."""
    if not isinstance(raw, str) or len(raw) > 1000:
        raise ValueError("folder must be text")
    new = Path(raw.strip()).expanduser() if raw.strip() else notes_store.DEFAULT
    if not new.is_absolute():
        raise ValueError("use a full path, like C:\\Users\\you\\Documents\\python notes or ~/Documents/python notes")
    if new.exists() and not new.is_dir():
        raise ValueError("that path is a file, not a folder")
    old = notes_store.DATA
    if old.resolve() in new.resolve().parents:
        raise ValueError("pick a folder outside the current save folder")
    with notes_store.LOCK:
        if new != old and old.is_dir() and not (new.exists() and any(new.iterdir())):
            shutil.copytree(old, new, dirs_exist_ok=True)
        new.mkdir(parents=True, exist_ok=True)
        notes_store.DATA = new
    save_setting("folder", None if new == notes_store.DEFAULT else str(new))


def settings_info() -> dict:
    clis = {"claude": CLAUDE or "", "codex": CODEX or "", **{pid: AGY or "" for pid in AGY_PROFILES}}
    ready = {
        "claude": bool(CLAUDE) or via_proxy("claude"),
        "codex": bool(CODEX) or via_proxy("codex"),
        **{pid: antigravity_ready(pid) for pid in AGY_PROFILES},
    }
    return {"folder": str(notes_store.DATA), "default": str(notes_store.DEFAULT), **ai_info(),
            "clis": clis, "ready": ready}


def ai_info() -> dict:
    models = model_options()  # may start a Codex model scan, so read `scanning` after it
    return {"provider": provider, "providers": PROVIDERS, "route": route(), "name": route_name(),
            "models": models, "scanning": scanning.is_set(), "proxy": via_proxy(), "hint": route_hint(),
            "antigravity": is_antigravity()}


def open_folder(path: Path):
    if os.name == "nt":
        os.startfile(path)  # File Explorer
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def check_images(images) -> list:
    if not isinstance(images, list) or len(images) > MAX_IMAGES:
        raise ValueError(f"send at most {MAX_IMAGES} pictures")
    for i in images:
        if not isinstance(i, dict) or i.get("media_type") not in IMAGE_TYPES \
                or not isinstance(i.get("data"), str) or len(i["data"]) > MAX_IMAGE_B64:
            raise ValueError("pictures must be PNG, JPEG, GIF or WebP and under about 4 MB")
        try:
            base64.b64decode(i["data"], validate=True)
        except binascii.Error:
            raise ValueError("a picture is not valid base64") from None
    return [{"media_type": i["media_type"], "data": i["data"]} for i in images]


class Handler(SimpleHTTPRequestHandler):
    # Windows registry can map .js to text/plain, which breaks ES modules.
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map,
                      ".js": "text/javascript", ".mjs": "text/javascript",
                      ".json": "application/json", ".glb": "model/gltf-binary"}

    def end_headers(self):
        # Always check for a newer file, so edits show up on a normal reload (not stale CSS/JS).
        self.send_header("Cache-Control", "no-cache")
        # Cross-origin isolation, so the page can stop an endless loop with a KeyboardInterrupt (SharedArrayBuffer)
        # instead of restarting Python. "credentialless" still lets the CDN scripts and Google Fonts load.
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Embedder-Policy", "credentialless")
        super().end_headers()

    def do_GET(self):
        if self.path == "/api/ai-info":  # which route the helper uses and the models it can pick
            return self._json(200, ai_info())
        if self.path == "/api/settings":
            return self._json(200, settings_info())
        return super().do_GET()

    def do_POST(self):
        # Only this site may call the API: other websites could otherwise post here from your browser.
        origin = self.headers.get("Origin")
        if origin not in (None, f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}") \
                or not self.headers.get("Content-Type", "").startswith("application/json"):
            return self._json(403, {"error": "Requests must come from the practice site."})
        length = int(self.headers.get("Content-Length", 0))
        if length > MAX_BODY:
            return self._json(413, {"error": "Request too large."})
        if self.path == "/api/sync":
            try:
                return self._json(200, notes_store.sync(json.loads(self.rfile.read(length))))
            except (ValueError, TypeError) as e:
                return self._json(400, {"error": f"Bad request: {e}"})
        if self.path == "/api/open-folder":
            notes_store.DATA.mkdir(parents=True, exist_ok=True)
            try:
                open_folder(notes_store.DATA)
            except OSError as e:
                return self._json(500, {"error": f"Could not open the folder ({e}). It is {notes_store.DATA}"})
            return self._json(200, {"folder": str(notes_store.DATA)})
        if self.path == "/api/settings":
            try:
                body = json.loads(self.rfile.read(length))
                if "ai" in body:
                    set_provider(body["ai"])
                if "folder" in body:
                    set_folder(body["folder"])
                if body.get("scan"):
                    if is_antigravity():
                        antigravity_models(provider, force=True)
                    else:
                        scan_codex(force=True)
            except (ValueError, TypeError, AttributeError) as e:
                return self._json(400, {"error": str(e)})
            except OSError as e:
                return self._json(500, {"error": f"Could not use that folder: {e}"})
            return self._json(200, settings_info())
        if self.path != "/api/ai":
            return self.send_error(404)
        try:
            body = json.loads(self.rfile.read(length))
            kind, problem, text = body["kind"], str(body["problem"]), str(body["text"])
            model, effort = str(body.get("model", "")), str(body.get("effort", ""))
            images = check_images(body.get("images", [])) if kind == "chat" else []
            if model not in allowed_models() or effort not in EFFORTS:
                raise ValueError("unknown model or effort")
            if kind not in PROMPTS:
                raise ValueError("unknown kind")
            if not text.strip() or len(text) + len(problem) > LIMITS.get(kind, MAX_CHARS):
                raise ValueError("text is empty or too long")
        except (ValueError, KeyError, TypeError) as e:
            return self._json(400, {"error": f"Bad request: {e}"})
        try:
            reply = ask(PROMPTS[kind].format(problem=problem, text=text), model, effort, SYSTEMS.get(kind, SYSTEM), images)
            self._json(200, {"reply": reply})
        except subprocess.TimeoutExpired:
            self._json(504, {"error": f"The AI took longer than {TIMEOUT_S // 60} minutes. Try a lower effort or a faster model."})
        except RuntimeError as e:
            self._json(502, {"error": str(e)})

    def _json(self, code, data):
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


if __name__ == "__main__":
    load_settings()
    # 127.0.0.1 only: the AI endpoint runs a local CLI, so never expose it to the network.
    server = ThreadingHTTPServer(("127.0.0.1", PORT), partial(Handler, directory=str(ROOT)))
    print(f"Open http://localhost:{PORT}/site/   (Ctrl+C to stop)")
    server.serve_forever()
