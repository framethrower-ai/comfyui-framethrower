"""
FrameThrower client, plus the HTTP routes the node's own UI calls.

The token never reaches the browser. The grid inside the node is JavaScript, so
it cannot hold a PAT — anyone who exported a workflow would export the key with
it. Instead the JS calls back into ComfyUI's own aiohttp server (the routes at
the bottom of this file) and the Python side attaches the Authorization header.
This is the same shape as the workspace canvas, where /api/ft-search proxies to
framethrower.ai for exactly this reason.
"""

import json
import re
import os
import urllib.request
import urllib.error
import urllib.parse

HERE = os.path.dirname(os.path.realpath(__file__))
LEGACY_CONFIG_PATH = os.path.join(HERE, "config.json")

DEFAULT_BASE = "https://framethrower.ai"


def _user_config_path():
    """`ComfyUI/user/framethrower/config.json`, or None if that is unavailable.

    The token cannot live in custom_nodes/ on a real install: Manager clones as
    root in the Docker images, some deployments mount custom_nodes/ read-only,
    and updating the node would blow the file away. ComfyUI's user/ directory is
    writable by definition — it is where the frontend stores settings — and it
    survives an update.
    """
    try:
        import folder_paths

        base = folder_paths.get_user_directory()
    except Exception:  # noqa: BLE001 — not running inside ComfyUI
        return None
    if not base:
        return None
    return os.path.join(base, "framethrower", "config.json")


def _config_path():
    """The one file we read and write.

    A config.json sitting next to this module still wins, so installs that
    predate the move keep working and nobody's token silently relocates.
    """
    if os.path.isfile(LEGACY_CONFIG_PATH):
        return LEGACY_CONFIG_PATH
    return _user_config_path() or LEGACY_CONFIG_PATH


def _load_config():
    """Env wins over config.json so a shared box can key per-process."""
    cfg = {}
    path = _config_path()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
        except Exception as exc:  # a broken file should not kill the import
            print(f"[FrameThrower] could not read {path}: {exc}")
    return {
        "base_url": os.environ.get("FT_API_URL") or cfg.get("base_url") or DEFAULT_BASE,
        "token": os.environ.get("FT_API_TOKEN") or cfg.get("token") or "",
        "fal_key": os.environ.get("FAL_KEY") or cfg.get("fal_key") or "",
    }


def config():
    return _load_config()


class FrameThrowerError(RuntimeError):
    """`code` and `buy_credits` ride along so a failure the user can fix
    survives the trip to the node's UI as something clickable. Without them the
    grid can only print a sentence and leave someone to find the billing page
    on their own — which is what "Out of credits" used to do."""

    def __init__(self, message, code=None, buy_credits=None):
        super().__init__(message)
        self.code = code
        self.buy_credits = buy_credits


def _http_error(exc, base, body):
    """Turn an HTTPError into a FrameThrowerError, keeping what the server said.

    v1 answers a 402 with the two numbers that decide how much to buy — what
    the call cost and what is left — plus the URL to buy at. Replacing that
    with a fixed "Out of credits" string threw all three away.
    """
    try:
        detail = json.loads(body)
    except Exception:
        detail = {}
    msg = (detail.get("error") if isinstance(detail, dict) else None) or body

    if exc.code == 401:
        return FrameThrowerError("Token rejected. Sign in again.", code="unauthorized")
    if exc.code == 402:
        url = (isinstance(detail, dict) and detail.get("buy_credits")) or f"{base}/settings?tab=billing"
        # The URL is in the message as well as the field: at queue time this
        # lands in ComfyUI's error toast, where nothing is clickable and a
        # printed address is the only way out.
        return FrameThrowerError(
            f"{msg} Top up at {url}",
            code="insufficient_credits",
            buy_credits=url,
        )
    return FrameThrowerError(msg)


def _post(path, payload, token=None, base=None, timeout=60):
    cfg = _load_config()
    base = base or cfg["base_url"]
    token = token or cfg["token"]
    if not token:
        raise FrameThrowerError(
            "Not connected to FrameThrower. Click Connect on the node and "
            "approve it in the browser — no key to copy. (A FT_API_TOKEN "
            "environment variable also works, for headless installs.)"
        )

    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "comfyui-framethrower",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise _http_error(exc, base, exc.read().decode("utf-8", "replace")[:400]) from exc
    except urllib.error.URLError as exc:
        raise FrameThrowerError(f"Could not reach {base}: {exc.reason}") from exc


def _get(path, token=None, base=None, timeout=60):
    """An authenticated GET. Same error translation as _post, because a 401 or a
    402 means the same thing whichever verb produced it."""
    cfg = _load_config()
    base = base or cfg["base_url"]
    token = token or cfg["token"]
    if not token:
        raise FrameThrowerError(
            "Not connected to FrameThrower. Click Connect on the node and "
            "approve it in the browser — no key to copy."
        )
    req = urllib.request.Request(
        f"{base}{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "comfyui-framethrower",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise FrameThrowerError("No such film.") from exc
        raise _http_error(exc, base, exc.read().decode("utf-8", "replace")[:400]) from exc
    except urllib.error.URLError as exc:
        raise FrameThrowerError(f"Could not reach {base}: {exc.reason}") from exc


def frame_image(frame_id, size="full"):
    """One frame's file at a paid size — GET /api/v1/frames/{id}/image (API 2026-11-11).

    full = the original (5 credits), large = 1280px (2), depth = the depth map (2).
    Returns a signed link valid for an hour, or None. Raises FrameThrowerError on
    a 401/402 like every other call, so "out of credits" reaches the user.
    """
    if not frame_id:
        return None
    data = _get(f"/api/v1/frames/{urllib.parse.quote(str(frame_id))}/image?size={urllib.parse.quote(size)}")
    return ((data or {}).get("data") or {}).get("url")


# Smart search, on by default, because it is what framethrower.ai does and the
# node should return the same references as the website for the same words.
# Frames were embedded from full VLM sentences and people type fragments;
# benchmarked recall@10 is 0.72 raw against 0.88 rewritten.
#
# The most /api/v1/search returns in one call. Paging past it is what `offset`
# is for; v1 caps that at 500, so 500 frames is the deepest a query can go.
MAX_LIMIT = 50
MAX_OFFSET = 500

#: Filter params /api/v1/search accepts. An allow-list rather than forwarding
#: the whole body: the UI and the API should be able to disagree about a key
#: without this quietly shipping it upstream.
#
# Keep this in step with FILTERS in web/framethrower.js. A key present there and
# missing here is dropped silently: the dropdown works, the results do not
# change, and nothing says why. That has now happened twice — once for the whole
# set, once for `lighting`.
FILTER_KEYS = (
    "shot_type", "shot_size", "camera_angle", "time_of_day", "setting",
    "visual_style", "lens", "lens_character", "depth_of_field",
    "lighting", "lighting_type",
    "director", "genre", "era", "film_title", "year_min", "year_max",
)


def _row(r):
    """One /api/v1 result, flattened into what the node's UI and nodes.py want.

    v1 nests the film and the metadata; everything downstream was written
    against the flat shape, and flattening here keeps that one function wide
    rather than spreading `r["film"]["title"]` through the grid and the tensor
    loader both.
    """
    film = r.get("film") or {}
    meta = r.get("metadata") or {}
    return {
        "id": r.get("id"),
        # Small for the grid, full for the tensor. Both come from v1 directly —
        # no URL is assembled here, because IMAGE_BASE already carries /core and
        # rebuilding these by hand is how you get a 404 that looks like a bug.
        "src": r.get("thumbUrl") or r.get("imageUrl"),
        # Since API 2026-11-11 results carry a 480px preview and imageUrl is null:
        # the full-resolution file is bought per frame when it is actually used
        # (frame_image(), 5 credits). None here means "buy it on use".
        "fullSrc": r.get("imageUrl"),
        # The library's precomputed depth map. null for a frame that has none —
        # never the colour image, so a caller can trust it as geometry.
        "depthSrc": r.get("depthUrl"),
        "filmTitle": film.get("title"),
        "director": film.get("director"),
        "year": film.get("year"),
        "description": meta.get("sceneDescription"),
        # The film this frame came from, so the grid can offer to show the rest
        # of it without another lookup. frameCount is what the button's tooltip
        # promises before anything is fetched.
        "slug": film.get("slug"),
        "frameCount": film.get("frameCount"),
    }


def _film_row(r, film):
    """One /api/v1/films/frames result.

    A different shape from search: these rows carry no `film` object of their
    own — the film is stated once in `meta` — and the description sits at the
    top level rather than under `metadata`. Flattened to the same keys the grid
    and nodes.py already read, so a frame from a film listing and a frame from a
    search are interchangeable everywhere downstream.
    """
    directors = film.get("directors") or []
    return {
        "id": r.get("id"),
        "src": r.get("thumbUrl") or r.get("imageUrl"),
        "fullSrc": r.get("imageUrl"),
        "depthSrc": r.get("depthUrl"),
        "filmTitle": film.get("title"),
        "director": ", ".join(d for d in directors if d) or film.get("director"),
        "year": film.get("year"),
        "description": r.get("sceneDescription"),
        "slug": film.get("slug"),
        "frameCount": film.get("frameCount"),
    }


def search_full(query, limit=MAX_LIMIT, mode="hybrid", offset=0, filters=None, enhance=True, color=None):
    """Text search against the public, per-account API.

    /api/external/* was the wrong door: it checks one shared EXTERNAL_API_TOKEN
    belonging to FrameThrower's own apps, so a token minted for a person 401s
    against it. /api/v1 authenticates the token the pairing flow issues, meters
    it, and bills the right account — which is the whole point of signing in.
    """
    if not query or not query.strip():
        return [], {}
    payload = {
        "query": query.strip(),
        "limit": min(int(limit), MAX_LIMIT),
        "mode": mode,
        "offset": max(0, min(int(offset), MAX_OFFSET)),
    }
    if enhance:
        payload["enhance"] = True
    # Sent with the query, not instead of it — v1 fuses the two by rank.
    if color:
        payload["color"] = color
    for key, value in (filters or {}).items():
        if key in FILTER_KEYS and value not in (None, "", []):
            payload[key] = value
    data = _post("/api/v1/search", payload)
    return [_row(r) for r in (data.get("data") or [])], (data.get("meta") or {})


def film_frames(slug, page=1, per_page=MAX_LIMIT):
    """Every frame of one film, in the order the film runs.

    Not a search: no query, no ranking, no embedding. It is the answer to
    "what else is in this?", which a similarity search cannot give you — that
    returns frames that look alike, from anywhere in the library.
    """
    slug = str(slug or "").strip()
    if not slug:
        raise FrameThrowerError("A film slug is required.")
    qs = urllib.parse.urlencode({
        "slug": slug,
        "page": max(1, int(page)),
        "per_page": min(int(per_page), MAX_LIMIT),
    })
    data = _get(f"/api/v1/films/frames?{qs}")
    meta = data.get("meta") or {}
    film = meta.get("film") or {}
    return [_film_row(r, film) for r in (data.get("data") or [])], meta


def search(query, limit=MAX_LIMIT, mode="hybrid", offset=0, filters=None, enhance=True, color=None):
    """Rows only, for callers that do not care how the query was rewritten."""
    rows, _ = search_full(query, limit, mode, offset, filters, enhance, color)
    return rows


def search_color(hex_color, limit=MAX_LIMIT):
    """Frames dominated by a colour.

    A different endpoint from text search, not a filter on it — the colour
    histogram is its own index, and there is no way to ask for "this mood, in
    teal" in one call.
    """
    if not hex_color:
        return []
    data = _post(
        "/api/v1/search/color",
        {"color": hex_color, "limit": min(int(limit), MAX_LIMIT)},
    )
    return [_row(r) for r in (data.get("data") or [])]


def search_by_image(image_url):
    """Visually similar frames."""
    if not image_url:
        return []
    data = _post("/api/v1/search/image", {"imageUrl": image_url}, timeout=120)
    return [_row(r) for r in (data.get("data") or [])]


def _request_anon(url, payload=None, timeout=20):
    """A call with no Authorization header — the pairing endpoints, which by
    definition run before there is anything to authorise with."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={"Content-Type": "application/json", "User-Agent": "comfyui-framethrower"},
        method="POST" if payload is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:400]
        try:
            msg = json.loads(body).get("error") or body
        except Exception:
            msg = body
        raise FrameThrowerError(msg) from exc
    except urllib.error.URLError as exc:
        raise FrameThrowerError(f"Could not reach FrameThrower: {exc.reason}") from exc


def _post_anon(url, payload):
    return _request_anon(url, payload)


def _get_anon(url):
    return _request_anon(url)


def _save_token(token):
    """Write a token into config.json, preserving everything else in it.

    Returns True, or a string describing why not. Shared by the paste route and
    the pairing route so there is exactly one place that writes a credential.
    """
    path = _config_path()
    cfg = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
        except Exception:
            cfg = {}
    cfg["token"] = token
    cfg.setdefault("base_url", DEFAULT_BASE)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        os.chmod(path, 0o600)   # a credential, not a settings file
    except OSError as exc:
        return f"Could not write {path}: {exc}"
    return True


def fetch_bytes(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "comfyui-framethrower"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read()


# ── routes the node's UI talks to ────────────────────────────────────────────
# Registered on ComfyUI's own server. Guarded so importing this module outside
# ComfyUI (tests, linting) doesn't explode.
try:
    from aiohttp import web as _web
    from server import PromptServer as _PromptServer

    _routes = _PromptServer.instance.routes

    def _err(exc, status=502):
        """One error shape for the node's UI. `code` and `buy_credits` are what
        let the grid draw a button instead of a dead sentence."""
        payload = {"error": str(exc)}
        if getattr(exc, "code", None):
            payload["code"] = exc.code
        if getattr(exc, "buy_credits", None):
            payload["buy_credits"] = exc.buy_credits
        return _web.json_response(payload, status=status)

    @_routes.post("/framethrower/search")
    async def _route_search(request):
        try:
            body = await request.json()
            # Colour with no words is still the colour endpoint — there is no
            # query to fuse with, and /search/color is what it is for.
            if body.get("color") and not (body.get("query") or "").strip():
                return _web.json_response({
                    "results": search_color(body["color"], int(body.get("limit", MAX_LIMIT))),
                    "exhausted": True,
                })
            if body.get("imageUrl"):
                results = search_by_image(body["imageUrl"])
                return _web.json_response({"results": results, "exhausted": True})
            limit = int(body.get("limit", MAX_LIMIT))
            offset = int(body.get("offset", 0))
            results, meta = search_full(
                body.get("query", ""), limit=limit,
                mode=body.get("mode", "hybrid"), offset=offset,
                filters={k: body[k] for k in FILTER_KEYS if k in body},
                enhance=bool(body.get("enhance", True)),
                color=body.get("color"),
            )
            # Exhausted when the page came back short, or when the next page
            # would start past what v1 will rank.
            exhausted = len(results) < limit or (offset + limit) >= MAX_OFFSET
            return _web.json_response({
                "results": results,
                "exhausted": exhausted,
                # So the grid can page against the same rewritten query rather
                # than drifting back to the raw one on page two.
                "enhancedQuery": meta.get("enhancedQuery"),
            })
        except FrameThrowerError as exc:
            return _err(exc)
        except Exception as exc:  # noqa: BLE001 - surface anything to the node UI
            return _web.json_response({"error": f"{type(exc).__name__}: {exc}"}, status=500)

    @_routes.post("/framethrower/image")
    async def _route_image(request):
        """The full-resolution file for a frame dragged out of the grid (5 credits)."""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            url = frame_image(body.get("id"), str(body.get("size") or "full"))
        except FrameThrowerError as exc:
            return _err(exc)
        return _web.json_response({"url": url})

    @_routes.post("/framethrower/film")
    async def _route_film(request):
        """Every frame of one film, paged.

        Its own route rather than a flag on /search because it is not a search:
        no query, no ranking, nothing metered as one.
        """
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        slug = str(body.get("slug") or "").strip()
        if not slug:
            return _web.json_response({"error": "slug is required"}, status=400)
        try:
            rows, meta = film_frames(slug, page=body.get("page", 1),
                                     per_page=body.get("per_page", MAX_LIMIT))
        except FrameThrowerError as exc:
            return _err(exc)
        return _web.json_response({
            "results": rows,
            "page": meta.get("page", 1),
            "totalPages": meta.get("totalPages", 1),
            "total": meta.get("total", len(rows)),
            "film": meta.get("film") or {},
        })

    @_routes.post("/framethrower/save")
    async def _route_save(request):
        """Download a frame into ComfyUI's input folder and return its filename.

        This is what makes a dragged frame a real LoadImage node rather than a
        second FrameThrower node. LoadImage reads from the input folder by name
        — it has no notion of a URL — so the picture has to exist on disk before
        a node can point at it. The upside is that what lands on the canvas is
        an ordinary Comfy node that works in any workflow, with no dependency on
        this package at all.
        """
        try:
            body = await request.json()
            url = (body.get("url") or "").strip()
            name = (body.get("name") or "frame").strip()
        except Exception:
            return _web.json_response({"error": "Bad request"}, status=400)
        if not url.startswith(("http://", "https://")):
            return _web.json_response({"error": "A frame URL is required"}, status=400)

        try:
            import folder_paths
            input_dir = folder_paths.get_input_directory()
        except Exception:
            input_dir = os.path.join(os.getcwd(), "input")
        os.makedirs(input_dir, exist_ok=True)

        # Keep the film in the filename so the input folder stays readable, and
        # the frame id so two stills from one film do not collide.
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:60].strip("_") or "frame"
        # Extension follows the URL, because a depth map is .webp and the old
        # png-or-jpg rule would have written webp bytes into a file called .jpg.
        # PIL sniffs content so it would still open, but every tool downstream
        # that trusts the name would be wrong.
        low = url.lower().split("?")[0]
        ext = ".png" if low.endswith(".png") else ".webp" if low.endswith(".webp") else ".jpg"
        filename = f"ft_{safe}{ext}"
        path = os.path.join(input_dir, filename)

        # Already downloaded — same frame dragged twice is the same file.
        if not os.path.isfile(path):
            try:
                data = fetch_bytes(url, timeout=30)
            except Exception as exc:  # noqa: BLE001
                return _web.json_response({"error": f"Could not fetch the frame: {exc}"}, status=502)
            try:
                with open(path, "wb") as fh:
                    fh.write(data)
            except OSError as exc:
                return _web.json_response({"error": f"Could not write to {input_dir}: {exc}"}, status=500)

        return _web.json_response({"filename": filename})

    @_routes.post("/framethrower/pair")
    async def _route_pair(request):
        """Ask framethrower.ai for a pairing code.

        Unauthenticated by nature — this is what runs when there are no
        credentials yet. The code it returns is inert until a signed-in person
        approves it at /link.
        """
        cfg = _load_config()
        try:
            data = _post_anon(f"{cfg['base_url']}/api/device/start", {"client": "comfyui"})
        except FrameThrowerError as exc:
            return _web.json_response({"error": str(exc)}, status=502)
        return _web.json_response(data)

    @_routes.get("/framethrower/pair/poll")
    async def _route_pair_poll(request):
        """One poll. The node drives the loop, so a hung request cannot wedge
        ComfyUI's event loop the way a server-side wait would."""
        device_id = request.query.get("deviceId", "")
        if not device_id:
            return _web.json_response({"error": "deviceId is required"}, status=400)
        cfg = _load_config()
        try:
            data = _get_anon(f"{cfg['base_url']}/api/device/poll?deviceId={device_id}")
        except FrameThrowerError as exc:
            return _web.json_response({"error": str(exc)}, status=502)

        # Approved: save the token here rather than handing it to the browser.
        if data.get("status") == "approved" and data.get("token"):
            if os.environ.get("FT_API_TOKEN"):
                return _web.json_response(
                    {"error": "FT_API_TOKEN is set in the environment and overrides anything saved here."},
                    status=409,
                )
            saved = _save_token(data["token"])
            if saved is not True:
                return _web.json_response({"error": saved}, status=500)
            return _web.json_response({"status": "approved"})
        return _web.json_response({"status": data.get("status", "pending")})

    @_routes.delete("/framethrower/connect")
    async def _route_disconnect(request):
        """Forget the token. Leaves base_url and fal_key alone — signing out of
        FrameThrower should not also wipe an unrelated fal key."""
        if os.environ.get("FT_API_TOKEN"):
            return _web.json_response(
                {"error": "FT_API_TOKEN is set in the environment. Unset it to sign out."},
                status=409,
            )
        path = _config_path()
        cfg = {}
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    cfg = json.load(fh)
            except Exception:
                cfg = {}
        cfg["token"] = ""
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, indent=2)
        except OSError as exc:
            return _web.json_response({"error": f"Could not write {path}: {exc}"}, status=500)
        return _web.json_response({"ok": True})

    @_routes.get("/framethrower/status")
    async def _route_status(request):
        cfg = _load_config()
        return _web.json_response(
            {
                "configured": bool(cfg["token"]),
                "baseUrl": cfg["base_url"],
                "fal": bool(cfg["fal_key"]),
                # An env-supplied token cannot be replaced from the UI — writing
                # config.json would have no effect while the variable is set,
                # and silently doing nothing is worse than saying so.
                "fromEnv": bool(os.environ.get("FT_API_TOKEN")),
                "connectUrl": f"{cfg['base_url']}/settings?tab=api",
            }
        )

    @_routes.post("/framethrower/connect")
    async def _route_connect(request):
        """Save a token from the node's Connect panel.

        Verified before it is written: a token that is wrong should fail here,
        in front of the person who just pasted it, rather than later inside a
        queued graph where the error reads as a broken node.
        """
        try:
            token = (await request.json()).get("token", "").strip()
        except Exception:
            return _web.json_response({"error": "Bad request"}, status=400)
        if not token:
            return _web.json_response({"error": "Paste a token first."}, status=400)
        if os.environ.get("FT_API_TOKEN"):
            return _web.json_response(
                {"error": "FT_API_TOKEN is set in the environment and overrides anything saved here. Unset it first."},
                status=409,
            )
        try:
            _post("/api/v1/search", {"query": "test", "limit": 1}, token=token)
        except FrameThrowerError as exc:
            # The check search costs 2 credits, so an empty balance failed it and
            # the token was rejected as bad — locking someone out of the very
            # panel that tells them to top up. A 402 only reaches an account
            # that authenticated, which is the whole question here.
            if getattr(exc, "code", None) != "insufficient_credits":
                return _web.json_response({"error": str(exc)}, status=401)

        saved = _save_token(token)
        if saved is not True:
            return _web.json_response({"error": saved}, status=500)
        return _web.json_response({"ok": True})

except Exception as exc:  # noqa: BLE001
    print(f"[FrameThrower] UI routes not registered ({type(exc).__name__}: {exc})")
