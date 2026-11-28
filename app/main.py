from __future__ import annotations

import asyncio
import hashlib
import json
import time
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from app import alerts, auth, diag
from app.config import app_password, database_path, git_sha, mail_imap_config
from app.db import (
    CAPTURED_SOURCE_ID,
    add_highlight,
    add_item_to_list,
    add_source_to_list,
    all_lists,
    all_sources,
    archive_item_in_list,
    clear_highlights_exported,
    clear_source_notice,
    connect,
    count_for_list,
    create_device,
    data_version,
    delete_device,
    delete_highlight,
    delete_highlights,
    delete_item,
    delete_list,
    delete_other_browsers,
    delete_source,
    devices_of_kind,
    exported_items_with_highlights,
    find_list_by_name,
    find_source_by_feed_url,
    format_when,
    get_device,
    get_highlight,
    get_highlights_by_ids,
    get_item,
    get_list,
    get_source,
    has_pending_source_notice,
    highlights_for_item,
    image_urls,
    images_in_block_range,
    init_db,
    insert_list,
    insert_source,
    is_item_in_list,
    items_due_for_export,
    items_for_list,
    items_for_source,
    lists_for_home_edit,
    lists_with_items,
    mark_highlights_exported,
    mark_item_read,
    mark_item_seen,
    mark_item_unread,
    membership_label,
    move_list,
    overlapping_highlights,
    reading_length,
    remove_source_from_list,
    rename_device,
    rename_list,
    rename_source,
    set_data_version,
    set_highlight_key,
    set_highlight_section_title,
    set_highlight_subsection_title,
    set_item_exported_note_path,
    set_item_progress,
    set_list_offline,
    set_list_on_home,
    set_source_offline,
    source_byline,
    source_id_for,
    source_memberships,
    touch_item_highlights,
    unarchive_item_in_list,
    unread_items_for_source,
    video_length,
)
from app.ingest import (
    capture_article,
    discover_feed,
    ingest_all_sources,
    ingest_url,
    normalize_user_url,
    source_kind_for,
    youtube_video_id,
)
from app.mail import ingest_mail
from app.obsidian import (
    export_note,
    highlights_export_differently,
    highlights_have_links,
    highlights_in_a_single_list_item,
)
from app.urls import css_url, web_url

APP_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
templates.env.filters["web_url"] = web_url
templates.env.filters["css_url"] = css_url
templates.env.globals["format_when"] = format_when
templates.env.globals["reading_length"] = reading_length


def item_length(item) -> str:
    """A video's own length, or a text item's reading time. A video whose length
    is not known shows none, never a reading time for its description."""
    if youtube_video_id(item["url"]):
        seconds = item["duration_seconds"]
        return video_length(seconds) if seconds else ""
    return reading_length(item["word_count"])


templates.env.globals["item_length"] = item_length


def item_source_name(item) -> str:
    """The name shown under an article's title: the feed, newsletter or channel
    it came from. A saved link has no source of its own, so it shows the site
    name its page gave, or else the link's web address; none if it has neither."""
    if item["source_id"] != CAPTURED_SOURCE_ID:
        return item["source_title"] or ""
    if item["site_name"]:
        return item["site_name"]
    try:
        host = urlparse(item["url"] or "").hostname or ""
    except ValueError:
        return ""
    return host.removeprefix("www.")


templates.env.globals["item_source_name"] = item_source_name


def _sources_notice_pending() -> bool:
    conn = connect()
    try:
        init_db(conn)
        return has_pending_source_notice(conn)
    finally:
        conn.close()


templates.env.globals["sources_notice_pending"] = _sources_notice_pending

NO_FEED = "We could not find a feed."
TIMED_NOTE = "Timed list · only recent items"
UNTIMED_NOTE = "Not timed"
# Most images the device downloads ahead for Read Later, across all articles:
# enough for a good stack of saved reading without filling a phone's storage.
OFFLINE_IMAGE_CAP = 200


# Brasilia has had no daylight saving since 2019, so a fixed offset is exact.
EXPORT_TIMEZONE = timezone(timedelta(hours=-3), "BRT")
templates.env.globals["signed_in_words"] = lambda stamp: auth.signed_in_words(
    stamp, EXPORT_TIMEZONE
)
templates.env.globals["last_used_words"] = auth.last_used_words
EXPORT_HOUR = 5


def _latest_export_run(now: datetime) -> datetime:
    local = now.astimezone(EXPORT_TIMEZONE)
    run = local.replace(hour=EXPORT_HOUR, minute=0, second=0, microsecond=0)
    if run > local:
        run -= timedelta(days=1)
    return run.astimezone(UTC)


def _next_export_run(now: datetime) -> datetime:
    return _latest_export_run(now) + timedelta(days=1)


def _run_startup_catch_up() -> None:
    _queue_reexports()
    # Only what a missed 5am run would have sent: a restart mid-day never
    # exports highlights that are still being worked on.
    _run_due_exports(_latest_export_run(datetime.now(UTC)))


# Notes exported before an export fix are sent once more, but only those the
# fix changes. The database's data version counts the fixes already applied,
# so a new fix goes at the end of the list and runs once on the next start;
# the catch-up right after sends what was queued.
_REEXPORT_FIXES = [
    highlights_have_links,  # links inside highlights survive
    highlights_export_differently,  # sentences the source wrapped stay whole
    highlights_in_a_single_list_item,  # one list item is a plain bullet
]


def _queue_reexports() -> None:
    conn = connect()
    try:
        init_db(conn)
        pending = _REEXPORT_FIXES[data_version(conn) :]
        if not pending:
            return
        for item in exported_items_with_highlights(conn):
            highlights = highlights_for_item(conn, item["id"])
            if any(fix(item, highlights) for fix in pending):
                clear_highlights_exported(conn, item["id"])
        set_data_version(conn, len(_REEXPORT_FIXES))
        conn.commit()
    finally:
        conn.close()


async def _daily_export_check_loop() -> None:
    try:
        # In a thread: a large catch-up (the one-time link re-send) must not
        # hold up requests while it talks to GitHub.
        await asyncio.to_thread(_run_startup_catch_up)
    except Exception:  # noqa: BLE001, S110 - the background check must never crash the app
        pass
    while True:
        run_at = _next_export_run(datetime.now(UTC))
        await asyncio.sleep((run_at - datetime.now(UTC)).total_seconds())
        try:
            _run_due_exports(run_at)
        except Exception:  # noqa: BLE001, S110 - the background check must never crash the app
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    conn = connect()
    try:
        init_db(conn)
        conn.commit()
    finally:
        conn.close()
    task = asyncio.create_task(_daily_export_check_loop())
    yield
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


app = FastAPI(title="Reader", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")


@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    response = await call_next(request)
    if request.scope["path"].startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def _signed_in_device(token: str | None):
    conn = connect()
    try:
        init_db(conn)
        device = auth.signed_in_device(conn, token)
        return dict(device) if device else None
    finally:
        conn.close()


@app.middleware("http")
async def require_sign_in(request: Request, call_next):
    # The path the router serves. Never request.url.path: Starlette rebuilds
    # that from the Host header, so "Host: x/static" made /lists look open.
    path = request.scope["path"]
    if auth.is_open(path):
        return await call_next(request)
    token = request.cookies.get(auth.SESSION_COOKIE)
    device = await run_in_threadpool(_signed_in_device, token) if token else None
    request.state.access = False
    if device is None:
        # A developer's tooling sends an access key as a bearer header. It
        # may use everything except the pages that manage devices and keys.
        key = auth.bearer_token(request)
        if key and await run_in_threadpool(_is_access_key, key):
            if auth.is_device_management(path):
                return Response("Not available to an access key", status_code=403)
            request.state.device = None
            request.state.access = True
            return await call_next(request)
        # The tools that save a page carry a key instead of a cookie, which
        # only the route can read from the form.
        if path == "/capture" and request.method == "POST":
            request.state.device = None
            return await call_next(request)
        return auth.turn_away(request)
    request.state.device = device
    return await call_next(request)


@app.middleware("http")
async def trace_requests(request: Request, call_next):
    path = request.scope["path"]
    if path.startswith("/static/") or path in diag.QUIET_PATHS:
        return await call_next(request)
    started = diag.request_started()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        diag.request_finished(request.method, path, status, started)


@app.middleware("http")
async def check_host_and_framing(request: Request, call_next):
    # A Host header is a hostname and maybe a port. Anything else (a slash,
    # "?", "#", "@") is refused before it can bend a URL built from it.
    host = request.headers.get("host", "")
    if not auth.host_is_plain(host):
        return Response("Bad Host header", status_code=400)
    # A change sent from another website is refused before anything runs.
    # SameSite cookies alone would let a sibling subdomain through once the
    # app is on a domain of its own. No Origin at all (the Shortcut, tools)
    # goes on to the usual sign-in and key checks.
    if request.method not in ("GET", "HEAD", "OPTIONS") and not auth.same_origin(
        request.headers.get("origin"), host
    ):
        return Response("Not accepted from another site", status_code=403)
    response = await call_next(request)
    # No other site may show these pages in a frame (a hidden Revoke button).
    response.headers["X-Frame-Options"] = "DENY"
    # Only the app's own script files run: no inline script, no inline
    # handler, no javascript: link, whatever markup reaches a page.
    response.headers["Content-Security-Policy"] = (
        "script-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    )
    return response


def _sources_view(conn, rows) -> list[dict]:
    result = []
    for row in rows:
        memberships = source_memberships(conn, row["id"])
        result.append(
            {
                **dict(row),
                "byline": source_byline(row["kind"], memberships),
                "unlisted": not memberships,
            }
        )
    return result


SOURCE_GROUP_ORDER = (("mail", "Newsletter"), ("rss", "RSS"), ("youtube", "YouTube"))


def _grouped_sources(sources: list[dict]) -> list[dict]:
    groups = []
    for kind, label in SOURCE_GROUP_ORDER:
        matching = [source for source in sources if source["kind"] == kind]
        if matching:
            groups.append({"label": label, "sources": matching})
    return groups


@app.get("/")
def home(request: Request, flash: str = ""):
    conn = connect()
    try:
        init_db(conn)
        lists = [
            section
            for section in lists_with_items(conn, limit_per_list=6)
            if section["items"]
        ]
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "home.html",
        {"nav": "home", "lists": lists, "flash": flash},
    )


def _is_access_key(key: str) -> bool:
    conn = connect()
    try:
        init_db(conn)
        return auth.valid_access_key(conn, key) is not None
    finally:
        conn.close()


def _is_save_key(key: str) -> bool:
    conn = connect()
    try:
        init_db(conn)
        return auth.valid_save_key(conn, key) is not None
    finally:
        conn.close()


def _bookmarklet_href(request: Request) -> str:
    """A button that opens Reader's hand-off page in a new tab and passes it
    the page being saved, as the browser rendered it. It carries no key: the
    tab saves with the browser's own sign-in. The page is handed only to a
    tab on this app's origin, and only once that tab asks for it."""
    origin = str(request.base_url).rstrip("/")
    script = (
        "(function(){"
        f'var o="{origin}";'
        'var w=window.open(o+"/capture/from-page?url="+encodeURIComponent(location.href),"_blank");'
        "if(!w)return;"
        'var d={type:"reader-page",url:location.href,html:document.documentElement.outerHTML};'
        'window.addEventListener("message",function(e){'
        'if(e.source===w&&e.origin===o&&e.data==="reader-ready")w.postMessage(d,o);'
        "});"
        "})();"
    )
    return "javascript:" + script


@app.get("/settings")
def settings_page(request: Request):
    mail_config = mail_imap_config()
    newsletter_address = mail_config[1] if mail_config else None
    conn = connect()
    try:
        init_db(conn)
        lists = lists_for_home_edit(conn)
        browser_count = len(devices_of_kind(conn, "browser"))
        key_count = len(devices_of_kind(conn, "key"))
        access_count = len(devices_of_kind(conn, "access"))
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "nav": "home",
            "lists": lists,
            "browser_count": browser_count,
            "key_count": key_count,
            "access_count": access_count,
            "newsletter_address": newsletter_address,
        },
    )


def _login_response(
    request: Request,
    status: int = 200,
    wrong: bool = False,
    next_path: str = "/",
):
    locked = auth.locked_for(auth.client_id(request))
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "wrong": wrong and not locked and bool(app_password()),
            "locked": auth.minutes_left(locked) if locked else None,
            "no_password": not app_password(),
            "next_path": next_path,
        },
        status_code=429 if locked else status,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/login")
async def login_page(request: Request, next: str = "/"):
    token = request.cookies.get(auth.SESSION_COOKIE)
    if token and await run_in_threadpool(_signed_in_device, token):
        return RedirectResponse(auth.safe_next(next), status_code=303)
    return _login_response(request, next_path=auth.safe_next(next))


def _start_sign_in(name: str) -> str:
    token = auth.new_token()
    conn = connect()
    try:
        init_db(conn)
        create_device(conn, "browser", name, auth.token_hash(token), auth.epoch(), auth.now())
        conn.commit()
    finally:
        conn.close()
    return token


@app.post("/login")
async def login_submit(request: Request, background: BackgroundTasks):
    form = await request.form()
    next_path = auth.safe_next(str(form.get("next") or "/"))
    client = auth.client_id(request)
    if auth.locked_for(client):
        return _login_response(request, status=401, next_path=next_path)
    if not auth.password_matches(str(form.get("password") or "")):
        if app_password() and auth.note_failed_login(client):
            background.add_task(alerts.locked_out, client)
        return _login_response(request, status=401, wrong=True, next_path=next_path)
    auth.note_good_login(client)
    name = auth.device_name(
        request.headers.get("user-agent", ""), installed=form.get("installed") == "1"
    )
    token = await run_in_threadpool(_start_sign_in, name)
    background.add_task(alerts.new_sign_in, name, client)
    response = RedirectResponse(next_path, status_code=303)
    response.set_cookie(
        auth.SESSION_COOKIE,
        token,
        max_age=auth.COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto") == "https",
        path="/",
    )
    return response


@app.post("/logout")
def logout(request: Request):
    device = getattr(request.state, "device", None)
    if device:
        conn = connect()
        try:
            init_db(conn)
            delete_device(conn, device["id"])
            conn.commit()
        finally:
            conn.close()
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return response


DEVICE_NAME_LIMIT = 60


def _devices_flash(text: str) -> RedirectResponse:
    return RedirectResponse(f"/settings/devices?{urlencode({'flash': text})}", status_code=303)


@app.get("/settings/devices")
def devices_page(request: Request, flash: str = ""):
    conn = connect()
    try:
        init_db(conn)
        browsers = devices_of_kind(conn, "browser")
        keys = devices_of_kind(conn, "key")
        access_keys = devices_of_kind(conn, "access")
    finally:
        conn.close()
    here = request.state.device["id"]
    # This browser first, then the rest by when they were last used.
    ordered = sorted(browsers, key=lambda row: row["id"] != here)
    return templates.TemplateResponse(
        request,
        "devices.html",
        {
            "nav": "home",
            "flash": flash,
            "browsers": [{**dict(row), "is_here": row["id"] == here} for row in ordered],
            "has_others": len(browsers) > 1,
            "keys": [dict(row) for row in keys],
            "access_keys": [dict(row) for row in access_keys],
        },
    )


@app.post("/settings/devices/sign-out-others")
def devices_sign_out_others(request: Request):
    conn = connect()
    try:
        init_db(conn)
        count = delete_other_browsers(conn, request.state.device["id"])
        conn.commit()
    finally:
        conn.close()
    if not count:
        return _devices_flash("No other browsers are signed in")
    return _devices_flash(f"Signed out {count} other browser{'' if count == 1 else 's'}")


KEY_KINDS = {
    "shortcut": "iPhone Shortcut",
    "access": "Claude access",
}


@app.get("/settings/devices/keys/new")
def key_new_page(request: Request):
    return templates.TemplateResponse(request, "add_save_key.html", {"nav": "home"})


@app.post("/settings/devices/keys")
async def key_create(request: Request):
    form = await request.form()
    kind = str(form.get("kind") or "")
    if kind not in KEY_KINDS:
        raise HTTPException(status_code=400)
    access = kind == "access"
    key = auth.new_key("ak_" if access else "rk_")
    conn = connect()
    try:
        init_db(conn)
        create_device(
            conn,
            "access" if access else "key",
            KEY_KINDS[kind],
            auth.token_hash(key),
            auth.epoch() if access else None,
            auth.now(),
        )
        conn.commit()
    finally:
        conn.close()
    # Shown here, once: only a hash of it is kept, and it is not in any address.
    return templates.TemplateResponse(
        request,
        "save_key.html",
        {
            "nav": "home",
            "kind": kind,
            "name": KEY_KINDS[kind],
            "key": key,
            "capture_url": f"{str(request.base_url).rstrip('/')}/capture",
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/settings/bookmarklet")
def bookmarklet_page(request: Request):
    return templates.TemplateResponse(
        request,
        "bookmarklet.html",
        {"nav": "home", "bookmarklet_href": _bookmarklet_href(request)},
    )


def _device_or_404(conn, device_id: int):
    device = get_device(conn, device_id)
    if device is None:
        raise HTTPException(status_code=404)
    return device


@app.get("/settings/devices/{device_id}/rename")
def device_rename_page(request: Request, device_id: int, error: str | None = None):
    conn = connect()
    try:
        init_db(conn)
        device = _device_or_404(conn, device_id)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "rename_device.html",
        {"nav": "home", "device": dict(device), "name": device["name"], "error": error},
    )


@app.post("/settings/devices/{device_id}/rename")
async def device_rename_submit(request: Request, device_id: int):
    form = await request.form()
    name = str(form.get("name") or "").strip()[:DEVICE_NAME_LIMIT]
    conn = connect()
    try:
        init_db(conn)
        device = _device_or_404(conn, device_id)
        if not name:
            return templates.TemplateResponse(
                request,
                "rename_device.html",
                {
                    "nav": "home",
                    "device": dict(device),
                    "name": "",
                    "error": "A device needs a name.",
                },
            )
        rename_device(conn, device_id, name)
        conn.commit()
    finally:
        conn.close()
    return _devices_flash("Saved")


@app.post("/settings/devices/{device_id}/revoke")
def device_revoke(request: Request, device_id: int):
    if device_id == request.state.device["id"]:
        # Ending this one is Sign out, which also tidies the cookie.
        raise HTTPException(status_code=400)
    conn = connect()
    try:
        init_db(conn)
        device = get_device(conn, device_id)
        if device is None:
            return RedirectResponse("/settings/devices", status_code=303)
        delete_device(conn, device_id)
        conn.commit()
    finally:
        conn.close()
    return _devices_flash(f"Signed out {device['name']}")


@app.get("/home/edit")
def home_edit_page():
    # Choosing Home's lists moved into Settings; keep old bookmarks working.
    return RedirectResponse("/settings", status_code=303)


@app.post("/home/edit/{slug}/toggle")
def home_edit_toggle(slug: str):
    conn = connect()
    try:
        init_db(conn)
        row = get_list(conn, slug)
        if row is None:
            raise HTTPException(status_code=404)
        set_list_on_home(conn, slug, not row["on_home"])
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/settings", status_code=303)


@app.post("/home/edit/{slug}/move")
async def home_edit_move(request: Request, slug: str):
    form = await request.form()
    direction = str(form.get("direction") or "")
    conn = connect()
    try:
        init_db(conn)
        if get_list(conn, slug) is None:
            raise HTTPException(status_code=404)
        if direction in {"up", "down"}:
            move_list(conn, slug, direction)
            conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/settings", status_code=303)


@app.get("/lists")
def lists_page(request: Request):
    conn = connect()
    try:
        init_db(conn)
        lists = all_lists(conn)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "lists.html",
        {"nav": "lists", "lists": lists},
    )


@app.get("/lists/add")
def add_list(request: Request, error: str | None = None, name: str = ""):
    return templates.TemplateResponse(
        request,
        "add_list.html",
        {
            "nav": "lists",
            "error": error,
            "name": name,
            "back_href": "/lists",
            "form_action": "/lists/add",
            "hidden": {},
        },
    )


@app.post("/lists/add")
async def add_list_submit(request: Request):
    form = await request.form()
    name = str(form.get("name") or "").strip()
    if not name:
        return add_list(request)
    conn = connect()
    try:
        init_db(conn)
        existing = find_list_by_name(conn, name)
        if existing is not None:
            return RedirectResponse(f"/lists/{existing['slug']}", status_code=303)
        insert_list(conn, name)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/lists", status_code=303)


@app.get("/lists/{slug}/edit")
def edit_list(
    request: Request,
    slug: str,
    error: str | None = None,
    name: str | None = None,
):
    conn = connect()
    try:
        init_db(conn)
        named = get_list(conn, slug)
        if named is None:
            raise HTTPException(status_code=404)
        shown = named["name"] if name is None else name
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "edit_list.html",
        {
            "nav": "lists",
            "slug": slug,
            "name": shown,
            "error": error,
            "offline": bool(named["offline"]),
        },
    )


@app.post("/lists/{slug}/edit")
async def edit_list_submit(request: Request, slug: str):
    form = await request.form()
    name = str(form.get("name") or "").strip()
    error = None
    shown = name
    conn = connect()
    try:
        init_db(conn)
        named = get_list(conn, slug)
        if named is None:
            raise HTTPException(status_code=404)
        if not name:
            shown = ""
        else:
            existing = find_list_by_name(conn, name)
            if existing is not None and existing["slug"] != slug:
                error = "That name is already used."
            else:
                rename_list(conn, slug, name)
                conn.commit()
                return RedirectResponse(f"/lists/{slug}", status_code=303)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "edit_list.html",
        {
            "nav": "lists",
            "slug": slug,
            "name": shown,
            "error": error,
            "offline": bool(named["offline"]),
        },
    )


async def _offline_choice(request: Request) -> bool:
    form = await request.form()
    return str(form.get("offline") or "") == "1"


@app.post("/lists/{slug}/offline")
async def list_offline_submit(request: Request, slug: str):
    offline = await _offline_choice(request)
    conn = connect()
    try:
        init_db(conn)
        if get_list(conn, slug) is None:
            raise HTTPException(status_code=404)
        set_list_offline(conn, slug, offline)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/lists/{slug}/edit", status_code=303)


@app.post("/sources/{source_id}/offline")
async def source_offline_submit(request: Request, source_id: str):
    offline = await _offline_choice(request)
    conn = connect()
    try:
        init_db(conn)
        if get_source(conn, source_id) is None:
            raise HTTPException(status_code=404)
        set_source_offline(conn, source_id, offline)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/sources/{source_id}", status_code=303)


@app.post("/lists/{slug}/delete")
async def delete_list_submit(request: Request, slug: str):
    conn = connect()
    try:
        init_db(conn)
        named = get_list(conn, slug)
        if named is None:
            raise HTTPException(status_code=404)
        delete_list(conn, slug)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/lists", status_code=303)


@app.get("/lists/{slug}")
def list_page(request: Request, slug: str, flash: str = "", view: str = ""):
    conn = connect()
    try:
        init_db(conn)
        named = get_list(conn, slug)
        if named is None:
            raise HTTPException(status_code=404)
        is_later = slug == "later"
        archived = is_later and view == "archive"
        read = (not is_later) and view == "read"
        items = items_for_list(conn, slug, archived=archived, read=read)
        library_count = count_for_list(conn, slug) if is_later else None
        archive_count = count_for_list(conn, slug, archived=True) if is_later else None
        unread_count = count_for_list(conn, slug) if not is_later else None
        read_count = count_for_list(conn, slug, read=True) if not is_later else None
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "list.html",
        {
            "nav": "lists",
            "list_name": named["name"],
            "slug": slug,
            "items": items,
            "flash": flash,
            "view": view,
            "library_count": library_count,
            "archive_count": archive_count,
            "unread_count": unread_count,
            "read_count": read_count,
        },
    )


@app.get("/sources")
def sources_page(request: Request):
    conn = connect()
    try:
        init_db(conn)
        sources = _sources_view(conn, all_sources(conn))
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "sources.html",
        {"nav": "sources", "groups": _grouped_sources(sources)},
    )


@app.get("/sources/add")
def add_source(request: Request, error: str | None = None, url: str = ""):
    return templates.TemplateResponse(
        request,
        "add.html",
        {"nav": "sources", "error": error, "url": url},
    )


@app.post("/sources/add")
async def add_source_submit(request: Request):
    form = await request.form()
    raw = str(form.get("url") or "")
    if not raw.strip():
        return add_source(request)
    target = normalize_user_url(raw)
    if target is None:
        return add_source(request, error=NO_FEED, url=raw)
    discovered = discover_feed(target)
    if discovered is None:
        return add_source(request, error=NO_FEED, url=raw)
    conn = connect()
    try:
        init_db(conn)
        existing = find_source_by_feed_url(conn, discovered.feed_url)
    finally:
        conn.close()
    if existing is not None:
        return RedirectResponse(
            f"/sources/{existing['id']}?already=1", status_code=303
        )
    query = urlencode(
        {
            "feed_url": discovered.feed_url,
            "title": discovered.title,
            "item_count": str(discovered.item_count),
        }
    )
    return RedirectResponse(f"/sources/add/count?{query}", status_code=303)


@app.get("/sources/add/count")
def add_count_page(
    request: Request,
    feed_url: str = "",
    title: str = "RSS",
    item_count: int = 0,
):
    if not feed_url:
        return RedirectResponse("/sources/add", status_code=303)
    return templates.TemplateResponse(
        request,
        "add_count.html",
        {
            "nav": "sources",
            "feed_url": feed_url,
            "title": title,
            "item_count": item_count,
        },
    )


@app.post("/sources/add/count")
async def add_source_count(request: Request):
    form = await request.form()
    feed_url = str(form.get("feed_url") or "")
    title = str(form.get("title") or "RSS")
    item_count = _int_field(form.get("item_count"), 0)
    choice = str(form.get("backfill") or "")
    exact = str(form.get("exact") or "")
    backfill = _backfill_choice(choice, exact, item_count)
    if backfill is False:
        query = urlencode(
            {"feed_url": feed_url, "title": title, "item_count": str(item_count)}
        )
        return RedirectResponse(f"/sources/add/count?{query}", status_code=303)
    query = urlencode(
        {
            "feed_url": feed_url,
            "title": title,
            "item_count": str(item_count),
            "backfill": "" if backfill is None else str(backfill),
        }
    )
    return RedirectResponse(f"/sources/add/list?{query}", status_code=303)


@app.get("/sources/add/list")
def add_list_page(
    request: Request,
    feed_url: str = "",
    title: str = "RSS",
    item_count: int = 0,
    backfill: str = "",
):
    if not feed_url:
        return RedirectResponse("/sources/add", status_code=303)
    conn = connect()
    try:
        init_db(conn)
        lists = _chooser_lists(conn)
    finally:
        conn.close()
    list_query = _feed_query(feed_url, title, item_count, backfill)
    return templates.TemplateResponse(
        request,
        "add_source_list.html",
        {
            "nav": "sources",
            "feed_url": feed_url,
            "title": title,
            "item_count": item_count,
            "backfill": backfill,
            "lists": lists,
            "list_query": list_query,
            "count_query": urlencode(
                {
                    "feed_url": feed_url,
                    "title": title,
                    "item_count": str(item_count),
                }
            ),
        },
    )


@app.post("/sources/add/list")
async def add_source_list(request: Request):
    form = await request.form()
    feed_url = str(form.get("feed_url") or "")
    title = str(form.get("title") or "RSS")
    item_count = _int_field(form.get("item_count"), 0)
    backfill_raw = str(form.get("backfill") or "")
    list_slug = str(form.get("list_slug") or "").strip()
    return _continue_after_list(
        request,
        feed_url=feed_url,
        title=title,
        item_count=item_count,
        backfill_raw=backfill_raw,
        list_slug=list_slug or None,
    )


@app.get("/sources/add/new-list")
def add_source_new_list_page(
    request: Request,
    feed_url: str = "",
    title: str = "RSS",
    item_count: int = 0,
    backfill: str = "",
    error: str | None = None,
    name: str = "",
):
    if not feed_url:
        return RedirectResponse("/sources/add", status_code=303)
    list_query = _feed_query(feed_url, title, item_count, backfill)
    return templates.TemplateResponse(
        request,
        "add_list.html",
        {
            "nav": "sources",
            "error": error,
            "name": name,
            "back_href": f"/sources/add/list?{list_query}",
            "form_action": "/sources/add/new-list",
            "hidden": {
                "feed_url": feed_url,
                "title": title,
                "item_count": str(item_count),
                "backfill": backfill,
            },
        },
    )


@app.post("/sources/add/new-list")
async def add_source_new_list(request: Request):
    form = await request.form()
    feed_url = str(form.get("feed_url") or "")
    title = str(form.get("title") or "RSS")
    item_count = _int_field(form.get("item_count"), 0)
    backfill_raw = str(form.get("backfill") or "")
    name = str(form.get("name") or "").strip()
    if not feed_url:
        return RedirectResponse("/sources/add", status_code=303)
    if not name:
        return add_source_new_list_page(
            request,
            feed_url=feed_url,
            title=title,
            item_count=item_count,
            backfill=backfill_raw,
            name="",
        )
    conn = connect()
    try:
        init_db(conn)
        existing = find_list_by_name(conn, name)
        if existing is not None:
            slug = existing["slug"]
        else:
            slug = insert_list(conn, name)
            conn.commit()
    finally:
        conn.close()
    return _continue_after_list(
        request,
        feed_url=feed_url,
        title=title,
        item_count=item_count,
        backfill_raw=backfill_raw,
        list_slug=slug,
    )


@app.get("/sources/add/window")
def add_window_page(
    request: Request,
    feed_url: str = "",
    title: str = "RSS",
    item_count: int = 0,
    backfill: str = "",
    list_slug: str = "news",
):
    if not feed_url:
        return RedirectResponse("/sources/add", status_code=303)
    return templates.TemplateResponse(
        request,
        "add_window.html",
        {
            "nav": "sources",
            "feed_url": feed_url,
            "title": title,
            "item_count": item_count,
            "backfill": backfill,
            "list_slug": list_slug,
            "list_query": urlencode(
                {
                    "feed_url": feed_url,
                    "title": title,
                    "item_count": str(item_count),
                    "backfill": backfill,
                }
            ),
        },
    )


@app.post("/sources/add/window")
async def add_source_window(request: Request):
    form = await request.form()
    window = str(form.get("window") or "")
    if window not in {"day", "week"}:
        query = urlencode(
            {
                "feed_url": str(form.get("feed_url") or ""),
                "title": str(form.get("title") or "RSS"),
                "item_count": str(_int_field(form.get("item_count"), 0)),
                "backfill": str(form.get("backfill") or ""),
                "list_slug": "news",
            }
        )
        return RedirectResponse(f"/sources/add/window?{query}", status_code=303)
    return _commit_source(
        request,
        feed_url=str(form.get("feed_url") or ""),
        title=str(form.get("title") or "RSS"),
        list_slug="news",
        window=window,
        backfill_raw=str(form.get("backfill") or ""),
    )


@app.get("/sources/added/{source_id}")
def source_added(request: Request, source_id: str):
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404)
        memberships = source_memberships(conn, source_id)
    finally:
        conn.close()
    membership = memberships[0] if memberships else None
    return templates.TemplateResponse(
        request,
        "add_done.html",
        {
            "nav": "sources",
            "title": source["title"],
            "list_name": membership["list_name"] if membership else "",
            "timed": bool(membership) and membership["list_slug"] == "news",
            "unlisted": membership is None,
        },
    )


@app.get("/sources/{source_id}/items")
def source_items_page(request: Request, source_id: str, flash: str = ""):
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404)
        items = items_for_source(conn, source_id)
        clear_source_notice(conn, source_id)
        conn.commit()
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "source_items.html",
        {
            "nav": "sources",
            "source": source,
            "items": items,
            "flash": flash,
        },
    )


@app.post("/sources/{source_id}/rename")
async def source_rename(request: Request, source_id: str):
    form = await request.form()
    name = str(form.get("name") or "")
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404)
        rename_source(conn, source_id, name)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/sources/{source_id}?flash=Saved", status_code=303)


@app.post("/sources/{source_id}/delete")
def source_delete(source_id: str):
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404)
        pending = []
        for row in items_for_source(conn, source_id):
            item = get_item(conn, row["id"])
            if item is not None and _highlights_export_is_pending(item):
                pending.append((item, highlights_for_item(conn, item["id"])))
        delete_source(conn, source_id)
        conn.commit()
    finally:
        conn.close()
    # A final catch-up so highlights not yet exported are not lost with the
    # source. The vault keeps every note it already has.
    for item, highlights in pending:
        _best_effort_export(item, highlights)
    return RedirectResponse("/sources", status_code=303)


@app.get("/sources/{source_id}")
def source_page(
    request: Request,
    source_id: str,
    already: str = "",
    flash: str = "",
):
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404)
        memberships = source_memberships(conn, source_id)
        clear_source_notice(conn, source_id)
        conn.commit()
    finally:
        conn.close()
    membership_views = [
        {"list_slug": m["list_slug"], "label": membership_label(m)}
        for m in memberships
    ]
    return templates.TemplateResponse(
        request,
        "source.html",
        {
            "nav": "sources",
            "source": {
                **dict(source),
                "byline": source_byline(source["kind"], memberships),
            },
            "memberships": membership_views,
            "already": already == "1",
            "flash": flash,
        },
    )


@app.get("/sources/{source_id}/list")
def source_list_page(request: Request, source_id: str):
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404)
        joined = {m["list_slug"] for m in source_memberships(conn, source_id)}
        lists = [entry for entry in _chooser_lists(conn) if entry[0] not in joined]
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "source_list.html",
        {"nav": "sources", "source": source, "lists": lists},
    )


@app.post("/sources/{source_id}/list")
async def source_list_submit(request: Request, source_id: str):
    form = await request.form()
    list_slug = str(form.get("list_slug") or "").strip()
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404)
    finally:
        conn.close()
    if not list_slug:
        return RedirectResponse(f"/sources/{source_id}/list", status_code=303)
    return _apply_source_list(source_id, list_slug)


@app.post("/sources/{source_id}/lists/{list_slug}/remove")
def source_list_remove(source_id: str, list_slug: str):
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404)
        remove_source_from_list(conn, source_id, list_slug)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/sources/{source_id}?flash=Removed", status_code=303)


@app.get("/sources/{source_id}/new-list")
def source_new_list_page(
    request: Request, source_id: str, error: str | None = None, name: str = ""
):
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
    finally:
        conn.close()
    if source is None:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request,
        "add_list.html",
        {
            "nav": "sources",
            "error": error,
            "name": name,
            "back_href": f"/sources/{source_id}/list",
            "form_action": f"/sources/{source_id}/new-list",
            "hidden": {"source_id": source_id},
        },
    )


@app.post("/sources/{source_id}/new-list")
async def source_new_list_submit(request: Request, source_id: str):
    form = await request.form()
    name = str(form.get("name") or "").strip()
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404)
    finally:
        conn.close()
    if not name:
        return source_new_list_page(request, source_id, name="")
    conn = connect()
    try:
        init_db(conn)
        existing = find_list_by_name(conn, name)
        if existing is not None:
            slug = existing["slug"]
        else:
            slug = insert_list(conn, name)
            conn.commit()
    finally:
        conn.close()
    return _apply_source_list(source_id, slug)


@app.get("/sources/{source_id}/window")
def source_window_page(request: Request, source_id: str):
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
    finally:
        conn.close()
    if source is None:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request, "source_window.html", {"nav": "sources", "source": source}
    )


@app.post("/sources/{source_id}/window")
async def source_window_submit(request: Request, source_id: str):
    form = await request.form()
    window = str(form.get("window") or "")
    if window not in {"day", "week"}:
        return RedirectResponse(f"/sources/{source_id}/window", status_code=303)
    conn = connect()
    try:
        init_db(conn)
        source = get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404)
        add_source_to_list(conn, source_id, "news", window)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/sources/{source_id}?flash=Saved", status_code=303)


def _list_view(view: str | None) -> str | None:
    # Only a list's second tab (Read later's Archive, any other list's Read)
    # is worth carrying; anything else falls back to the list's first tab.
    return view if view in ("archive", "read") else None


def _list_url(slug: str, view: str | None, flash: str = "") -> str:
    params: dict[str, str] = {}
    if _list_view(view):
        params["view"] = view
    if flash:
        params["flash"] = flash
    return f"/lists/{slug}?{urlencode(params)}" if params else f"/lists/{slug}"


def _origin_url(
    from_source: str | None,
    from_list: str | None,
    from_home: str | None,
    view: str | None,
    flash: str,
) -> str:
    """Where an item action sends the reader back to: the page the item was
    opened from, same order as the item page's own Close."""
    if from_source:
        return f"/sources/{from_source}/items?{urlencode({'flash': flash})}"
    if from_home:
        return f"/?{urlencode({'flash': flash})}"
    if from_list:
        return _list_url(from_list, view, flash)
    return "/"


def _item_context_query(
    from_source: str | None,
    from_list: str | None,
    from_home: str | None = None,
    view: str | None = None,
) -> str:
    params: dict[str, str] = {}
    if from_source:
        params["from_source"] = from_source
    elif from_list:
        params["from_list"] = from_list
        if _list_view(view):
            params["view"] = view
    if from_home:
        params["from_home"] = from_home
    return f"?{urlencode(params)}" if params else ""


@app.get("/items/{item_id}")
def item_page(
    request: Request,
    item_id: int,
    from_source: str | None = None,
    from_list: str | None = None,
    from_home: str | None = None,
    view: str | None = None,
):
    conn = connect()
    try:
        init_db(conn)
        item = get_item(conn, item_id)
        # The service worker downloading Read Later ahead is not the reader
        # opening the article.
        if item is not None and request.headers.get("X-Reader-Prefetch") != "1":
            mark_item_seen(conn, item_id)
            conn.commit()
        in_read_later = item is not None and is_item_in_list(conn, item_id, "later")
        highlights = highlights_for_item(conn, item_id) if item is not None else []
    finally:
        conn.close()
    if item is None:
        raise HTTPException(status_code=404)
    highlights_json = json.dumps(
        [
            {
                "id": h["id"],
                "start_block": h["start_block"],
                "start_offset": h["start_offset"],
                "end_block": h["end_block"],
                "end_offset": h["end_offset"],
                "has_title": bool(h["section_title"] or h["subsection_title"]),
                "is_key": bool(h["is_key"]),
                # The rest is for building the highlight's own page offline.
                "text": h["text"],
                "section_title": h["section_title"],
                "subsection_title": h["subsection_title"],
            }
            for h in highlights
        ]
        # Lands inside a <script> element: highlighted text holding
        # "</script>" must not end it early.
    ).replace("</", "<\\/")
    if from_source and item["source_id"] == from_source:
        back = f"/sources/{from_source}/items"
    elif from_home:
        back = "/"
    elif from_list:
        back = _list_url(from_list, view)
    else:
        back = "/"
    context_query = _item_context_query(from_source, from_list, from_home, view)
    later_action = (
        f"/items/{item_id}/later{context_query}" if from_list != "later" else None
    )
    archive_action = f"/items/{item_id}/archive{context_query}"
    mark_read_action = (
        f"/items/{item_id}/read{context_query}"
        if from_list and from_list != "later"
        else None
    )
    # What each button does when the phone is offline (see initItemActions in
    # app.js): the address it posts to, the list the item moves in, where to
    # go next, and which of the page's <template> rows it becomes.
    archive_move = {
        "item": item_id,
        "list": "later",
        "action": "archive",
        "url": archive_action,
        "then": _origin_url(from_source, from_list, from_home, view, "Archived"),
        "row": "moved-row-archive",
    }
    moves = {
        "later": {
            "item": item_id,
            "list": "later",
            "action": "later",
            "url": later_action,
            "then": f"/items/{item_id}{context_query}",
            "row": "moved-row-later",
            # Saving offline unlocks this button.
            "archive": archive_move,
        },
        "archive": archive_move,
    }
    if mark_read_action:
        moves["read"] = {
            "item": item_id,
            "list": from_list,
            "action": "read",
            "url": mark_read_action,
            "then": _origin_url(from_source, from_list, from_home, view, "Read"),
            "row": "moved-row-read",
        }
    return templates.TemplateResponse(
        request,
        "item.html",
        {
            "nav": "home",
            "item": item,
            "video_id": youtube_video_id(item["url"]),
            "back": back,
            # When this copy was made, in ms: the phone may store it, and a
            # reading spot it saved since is newer than the one in it.
            "rendered_at": int(time.time() * 1000),
            "in_read_later": in_read_later,
            "later_action": later_action,
            "archive_action": archive_action,
            "delete_action": f"/items/{item_id}/delete{context_query}",
            "progress_action": f"/items/{item_id}/progress",
            "highlight_action": f"/items/{item_id}/highlights",
            "highlights_json": highlights_json,
            "moves": moves,
            "read_list": from_list if "read" in moves else None,
            "mark_read_action": mark_read_action,
        },
    )


@app.post("/items/{item_id}/progress")
async def item_save_progress(item_id: int, request: Request):
    form = await request.form()
    try:
        index = int(str(form.get("index") or ""))
    except ValueError:
        raise HTTPException(status_code=400)
    conn = connect()
    try:
        init_db(conn)
        item = get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404)
        set_item_progress(conn, item_id, index)
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


def _best_effort_export(item, highlights) -> None:
    try:
        return export_note(item, highlights, previous_path=item["exported_note_path"])
    except Exception:  # noqa: BLE001 - the vault export must never break the caller
        return None


def _export_item_highlights(item_id: int) -> None:
    conn = connect()
    try:
        init_db(conn)
        item = get_item(conn, item_id)
        if item is None:
            return
        highlights = highlights_for_item(conn, item_id)
    finally:
        conn.close()
    result = _best_effort_export(item, highlights)
    conn = connect()
    try:
        mark_highlights_exported(conn, item_id)
        if result is not None:
            set_item_exported_note_path(conn, item_id, result.get("path"))
        conn.commit()
    finally:
        conn.close()


def _highlights_export_is_pending(item) -> bool:
    touched = item["highlights_touched_at"]
    exported = item["highlights_exported_at"]
    return touched is not None and (exported is None or touched > exported)


def _export_if_pending(item) -> None:
    if _highlights_export_is_pending(item):
        _export_item_highlights(item["id"])


def _run_due_exports(run_at: datetime) -> None:
    conn = connect()
    try:
        init_db(conn)
        due = items_due_for_export(conn, run_at.astimezone(UTC).isoformat())
    finally:
        conn.close()
    for item in due:
        _export_item_highlights(item["id"])


@app.post("/items/{item_id}/highlights")
async def item_add_highlight(item_id: int, request: Request):
    form = await request.form()
    try:
        start_block = int(str(form.get("start_block") or ""))
        start_offset = int(str(form.get("start_offset") or ""))
        end_block = int(str(form.get("end_block") or ""))
        end_offset = int(str(form.get("end_offset") or ""))
    except ValueError:
        raise HTTPException(status_code=400)
    text = str(form.get("text") or "")
    if (end_block, end_offset) < (start_block, start_offset):
        raise HTTPException(status_code=400)
    try:
        merge_ids = [int(v) for v in form.getlist("merge_id")]
    except ValueError:
        raise HTTPException(status_code=400)
    conn = connect()
    try:
        init_db(conn)
        item = get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404)

        # Recomputed fresh from the final range every time, merge or not -
        # never a union of the merged rows' own image_urls, since a wider
        # range can span an image none of the narrower rows did. Also what
        # makes a double-click's empty-text, collapsed range (the block is
        # just an image) a real highlight rather than nothing worth saving:
        # a collapsed range or empty text is only acceptable when it still
        # resolves to at least one image.
        image_urls = images_in_block_range(item["body_html"], start_block, end_block)
        collapsed = (end_block, end_offset) == (start_block, start_offset)
        if not image_urls and (not text or collapsed):
            raise HTTPException(status_code=400)

        # One query: everything the new range actually overlaps, regardless
        # of what the client claims. A claimed merge_id that isn't in this
        # set is fabricated or stale (never trust the client to say what it
        # may delete without checking); anything in this set that wasn't
        # claimed is an undeclared overlap and blocks the save, same as
        # before merging existed.
        overlapping = overlapping_highlights(
            conn, item_id, start_block, start_offset, end_block, end_offset
        )
        # The exact same span saved already: a phone sending a queued
        # highlight again after losing the reply. Answer with that one.
        span = (start_block, start_offset, end_block, end_offset)
        for row in overlapping:
            if (row["start_block"], row["start_offset"], row["end_block"], row["end_offset"]) == span:
                return {
                    "ok": True,
                    "id": row["id"],
                    "has_title": bool(row["section_title"] or row["subsection_title"]),
                    "is_key": bool(row["is_key"]),
                }
        overlapping_ids = {row["id"] for row in overlapping}
        # A claimed id that no longer exists was deleted elsewhere while
        # the phone was offline: nothing left to merge, not a bad claim.
        merge_ids = [row["id"] for row in get_highlights_by_ids(conn, item_id, merge_ids)]
        merge_id_set = set(merge_ids)
        if not merge_id_set <= overlapping_ids:
            raise HTTPException(status_code=400)
        if overlapping_ids - merge_id_set:
            raise HTTPException(status_code=409)

        merging = get_highlights_by_ids(conn, item_id, merge_ids)
        for row in merging:
            # Overlapping isn't enough: the submitted range must fully cover
            # each highlight it's replacing, or the merge would silently
            # shrink it instead of extending it.
            if (start_block, start_offset) > (row["start_block"], row["start_offset"]) or (
                end_block,
                end_offset,
            ) < (row["end_block"], row["end_offset"]):
                raise HTTPException(status_code=400)

        section_title = None
        subsection_title = None
        is_key = any(row["is_key"] for row in merging)
        for row in merging:  # already ordered earliest-first
            if section_title is None and row["section_title"]:
                section_title = row["section_title"]
            if subsection_title is None and row["subsection_title"]:
                subsection_title = row["subsection_title"]

        if merging:
            delete_highlights(conn, [row["id"] for row in merging])

        highlight_id = add_highlight(
            conn,
            item_id,
            start_block,
            start_offset,
            end_block,
            end_offset,
            text,
            image_urls,
        )
        if section_title:
            set_highlight_section_title(conn, highlight_id, section_title)
        if subsection_title:
            set_highlight_subsection_title(conn, highlight_id, subsection_title)
        if is_key:
            set_highlight_key(conn, highlight_id, True)
        touch_item_highlights(conn, item_id)
        conn.commit()
    finally:
        conn.close()
    return {
        "ok": True,
        "id": highlight_id,
        "has_title": bool(section_title or subsection_title),
        "is_key": is_key,
    }


@app.get("/items/{item_id}/highlights/{highlight_id}")
def highlight_detail(request: Request, item_id: int, highlight_id: int):
    conn = connect()
    try:
        init_db(conn)
        highlight = get_highlight(conn, item_id, highlight_id)
    finally:
        conn.close()
    if highlight is None:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request,
        "highlight.html",
        {
            "nav": "home",
            "highlight": highlight,
            "back": f"/items/{item_id}#highlight-{highlight_id}",
            "section_title_action": f"/items/{item_id}/highlights/{highlight_id}/section-title",
            "subsection_title_action": (
                f"/items/{item_id}/highlights/{highlight_id}/subsection-title"
            ),
            "key_action": (
                f"/items/{item_id}/highlights/{highlight_id}/"
                f"{'unkey' if highlight['is_key'] else 'key'}"
            ),
            "delete_action": f"/items/{item_id}/highlights/{highlight_id}/delete",
        },
    )


def _highlight_title_page(
    request: Request, item_id: int, highlight_id: int, level: str
):
    conn = connect()
    try:
        init_db(conn)
        highlight = get_highlight(conn, item_id, highlight_id)
        if highlight is None:
            raise HTTPException(status_code=404)
        field = "section_title" if level == "section" else "subsection_title"
        shown = highlight[field] or ""
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "highlight_title.html",
        {
            "nav": "home",
            "label": "Section title" if level == "section" else "Subsection title",
            "text": highlight["text"],
            "title": shown,
            "back": f"/items/{item_id}/highlights/{highlight_id}",
            "save_action": f"/items/{item_id}/highlights/{highlight_id}/{level}-title",
        },
    )


async def _highlight_title_submit(
    request: Request, item_id: int, highlight_id: int, level: str
):
    form = await request.form()
    title = str(form.get("title") or "").strip() or None
    conn = connect()
    try:
        init_db(conn)
        highlight = get_highlight(conn, item_id, highlight_id)
        if highlight is None:
            raise HTTPException(status_code=404)
        if level == "section":
            set_highlight_section_title(conn, highlight_id, title)
        else:
            set_highlight_subsection_title(conn, highlight_id, title)
        touch_item_highlights(conn, item_id)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/items/{item_id}#highlight-{highlight_id}", status_code=303)


@app.get("/items/{item_id}/highlights/{highlight_id}/section-title")
def highlight_section_title(request: Request, item_id: int, highlight_id: int):
    return _highlight_title_page(request, item_id, highlight_id, "section")


@app.post("/items/{item_id}/highlights/{highlight_id}/section-title")
async def highlight_section_title_submit(
    request: Request, item_id: int, highlight_id: int
):
    return await _highlight_title_submit(request, item_id, highlight_id, "section")


@app.get("/items/{item_id}/highlights/{highlight_id}/subsection-title")
def highlight_subsection_title(request: Request, item_id: int, highlight_id: int):
    return _highlight_title_page(request, item_id, highlight_id, "subsection")


@app.post("/items/{item_id}/highlights/{highlight_id}/subsection-title")
async def highlight_subsection_title_submit(
    request: Request, item_id: int, highlight_id: int
):
    return await _highlight_title_submit(request, item_id, highlight_id, "subsection")


def _set_highlight_key(item_id: int, highlight_id: int, is_key: bool):
    conn = connect()
    try:
        init_db(conn)
        highlight = get_highlight(conn, item_id, highlight_id)
        if highlight is None:
            raise HTTPException(status_code=404)
        set_highlight_key(conn, highlight_id, is_key)
        touch_item_highlights(conn, item_id)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/items/{item_id}#highlight-{highlight_id}", status_code=303)


@app.post("/items/{item_id}/highlights/{highlight_id}/key")
def highlight_mark_key(item_id: int, highlight_id: int):
    return _set_highlight_key(item_id, highlight_id, True)


@app.post("/items/{item_id}/highlights/{highlight_id}/unkey")
def highlight_unmark_key(item_id: int, highlight_id: int):
    return _set_highlight_key(item_id, highlight_id, False)


@app.post("/items/{item_id}/highlights/{highlight_id}/delete")
def highlight_delete(item_id: int, highlight_id: int):
    conn = connect()
    try:
        init_db(conn)
        highlight = get_highlight(conn, item_id, highlight_id)
        if highlight is None:
            raise HTTPException(status_code=404)
        delete_highlight(conn, highlight_id)
        touch_item_highlights(conn, item_id)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/items/{item_id}", status_code=303)


@app.post("/items/{item_id}/later")
def item_add_later(
    item_id: int,
    from_source: str | None = None,
    from_list: str | None = None,
    from_home: str | None = None,
):
    conn = connect()
    try:
        init_db(conn)
        item = get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404)
        add_item_to_list(conn, item_id, "later")
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(
        f"/items/{item_id}{_item_context_query(from_source, from_list, from_home)}",
        status_code=303,
    )


@app.post("/items/{item_id}/archive")
def item_archive(
    item_id: int,
    from_source: str | None = None,
    from_list: str | None = None,
    from_home: str | None = None,
    view: str | None = None,
):
    conn = connect()
    try:
        init_db(conn)
        item = get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404)
        archive_item_in_list(conn, item_id, "later")
        conn.commit()
    finally:
        conn.close()
    _export_if_pending(item)
    return RedirectResponse(
        _origin_url(from_source, from_list, from_home, view, "Archived"),
        status_code=303,
    )


@app.post("/items/{item_id}/read")
def item_mark_read(
    item_id: int,
    from_list: str,
    from_source: str | None = None,
    from_home: str | None = None,
    view: str | None = None,
):
    conn = connect()
    try:
        init_db(conn)
        item = get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404)
        mark_item_read(conn, item_id, from_list)
        conn.commit()
    finally:
        conn.close()
    _export_if_pending(item)
    return RedirectResponse(
        _origin_url(from_source, from_list, from_home, view, "Read"),
        status_code=303,
    )


@app.post("/items/{item_id}/unread")
def item_mark_unread(item_id: int, from_list: str):
    conn = connect()
    try:
        init_db(conn)
        if get_item(conn, item_id) is None:
            raise HTTPException(status_code=404)
        mark_item_unread(conn, item_id, from_list)
        conn.commit()
    finally:
        conn.close()
    # Undoing a read never touches the vault: whatever was exported stays.
    return RedirectResponse(_list_url(from_list, "read", "Unread"), status_code=303)


@app.post("/items/{item_id}/unarchive")
def item_unarchive(item_id: int):
    conn = connect()
    try:
        init_db(conn)
        if get_item(conn, item_id) is None:
            raise HTTPException(status_code=404)
        unarchive_item_in_list(conn, item_id, "later")
        conn.commit()
    finally:
        conn.close()
    # Same as unread: moving back to Library never touches the vault.
    return RedirectResponse(
        _list_url("later", "archive", "Moved to Library"), status_code=303
    )


@app.post("/items/{item_id}/delete")
def item_delete(
    item_id: int,
    from_source: str | None = None,
    from_list: str | None = None,
    from_home: str | None = None,
    view: str | None = None,
):
    conn = connect()
    try:
        init_db(conn)
        item = get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404)
        pending = _highlights_export_is_pending(item)
        highlights = highlights_for_item(conn, item_id) if pending else []
        delete_item(conn, item_id)
        conn.commit()
    finally:
        conn.close()
    if pending:
        # A final catch-up so nothing highlighted but not yet exported is
        # lost. Deleting an item never removes its note from the vault
        # otherwise: the vault is the durable copy, not the local database.
        _best_effort_export(item, highlights)
    return RedirectResponse(
        _origin_url(from_source, from_list, from_home, view, "Deleted"),
        status_code=303,
    )


# A rendered page's HTML can run to megabytes (an X post does); the server's
# own limit for a form field is 1 MB.
CAPTURE_MAX_BYTES = 10 * 1024 * 1024


@app.get("/capture/from-page")
def capture_from_page(request: Request, url: str = ""):
    """Where the bookmarklet hands over the page being saved. Saved only on
    the hand-off, or a tap: never from the address alone, which any link
    could carry."""
    return templates.TemplateResponse(
        request,
        "capture_from_page.html",
        {"nav": "home", "url": web_url(url)},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/capture")
async def capture(request: Request):
    form = await request.form(max_part_size=CAPTURE_MAX_BYTES)
    if request.state.device is None and not request.state.access and not await run_in_threadpool(
        _is_save_key, str(form.get("key") or "").strip()
    ):
        raise HTTPException(
            status_code=401,
            detail="Needs a valid save key. Make a new one on the Devices page in Settings.",
        )
    url = str(form.get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Missing url")
    if web_url(url) is None:
        raise HTTPException(status_code=400, detail="Invalid url")
    html = form.get("html")
    html = str(html) if html else None
    conn = connect()
    try:
        init_db(conn)
        try:
            item_id, title = capture_article(conn, url, html=html)
        except httpx.InvalidURL:
            raise HTTPException(status_code=400, detail="Invalid url")
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Could not reach that page")
        conn.commit()
    finally:
        conn.close()
    item_url = f"/items/{item_id}"
    if request.query_params.get("format") == "html":
        return templates.TemplateResponse(
            request,
            "capture_result.html",
            {"nav": "home", "title": title, "item_url": item_url},
        )
    return {"item_id": item_id, "title": title, "item_url": item_url}


@app.post("/sync")
def sync():
    conn = connect()
    try:
        init_db(conn)
        diag.trace("sync-start")
        result = ingest_all_sources(conn)
        diag.trace("sync-feeds-done", f"created={result.get('created')} failed={result.get('failed')}")
        result["mail"] = ingest_mail(conn)
        conn.commit()
        diag.trace("sync-done")
    finally:
        conn.close()
    return result


@app.get("/offline/articles")
def offline_articles():
    """What the service worker keeps for offline: Home and every list page
    (fetched fresh each time, since they change), and each unread article of
    the lists and sources made available offline (Read later's Library to
    start with), with the ways in to it and, up to a cap, its images."""
    room = OFFLINE_IMAGE_CAP
    conn = connect()
    try:
        init_db(conn)
        lists = lists_for_home_edit(conn)
        sources = all_sources(conn)
        slugs = [row["slug"] for row in lists]
        pages = (
            ["/", "/lists"]
            + [f"/lists/{slug}" for slug in slugs]
            # Each list's second tab, where an item moved offline lands.
            + [_list_url(slug, "archive" if slug == "later" else "read") for slug in slugs]
            # Settings and Sources, to look at; what they change needs the server.
            + ["/settings", "/sources"]
            + [f"/lists/{slug}/edit" for slug in slugs]
            + [f"/sources/{source['id']}/items" for source in sources]
            + [f"/sources/{source['id']}" for source in sources]
            + list(OFFLINE_SHELLS)
        )
        # Every way in to each wanted article, in order: Read later first,
        # since its articles have no other way to be read later, so they
        # get the images first.
        wanted: dict[int, list[str]] = {}
        ordered = sorted(lists, key=lambda row: row["slug"] != "later")
        for row in ordered:
            if not row["offline"]:
                continue
            for item in items_for_list(conn, row["slug"]):
                url = f"/items/{item['id']}?from_list={row['slug']}"
                ways = wanted.setdefault(item["id"], [])
                ways.append(url)
                if row["on_home"]:
                    ways.append(f"{url}&from_home=1")
        for source in sources:
            if not source["offline"]:
                continue
            for item in unread_items_for_source(conn, source["id"]):
                url = f"/items/{item['id']}?from_source={source['id']}"
                wanted.setdefault(item["id"], []).append(url)
        articles = []
        # One article's text at a time: the whole list's at once is what
        # filled the machine before (see `_item_columns`).
        for item_id, urls in wanted.items():
            item = get_item(conn, item_id)
            images = []
            if room:
                images = image_urls(item["body_html"])[:room]
                room -= len(images)
            articles.append(
                {"urls": urls, "version": _article_version(conn, item), "images": images}
            )
    finally:
        conn.close()
    return {"pages": pages, "articles": articles}


def _article_version(conn, item) -> str:
    """What an article's stored copy shows that can change after it was
    saved: its highlights, reading spot and text (a feed item stored blank is
    filled in by a later sync). The phone downloads the copy again only when
    this differs from the one it holds."""
    shown = [
        item["title"],
        item["progress_index"],
        hashlib.sha1((item["body_html"] or "").encode()).hexdigest(),
        [dict(h) for h in highlights_for_item(conn, item["id"])],
    ]
    return hashlib.sha1(json.dumps(shown, default=str).encode()).hexdigest()[:12]


# Empty copies of the highlight page and its title pages. The service worker
# keeps them and app.js fills one in when a highlight's own page cannot be
# fetched: offline, or a highlight still waiting to sync.
OFFLINE_SHELLS = (
    "/offline/highlight",
    "/offline/highlight-title/section",
    "/offline/highlight-title/subsection",
)


@app.get("/offline/highlight")
def offline_highlight_shell(request: Request):
    return templates.TemplateResponse(
        request,
        "highlight.html",
        {
            "nav": "home",
            "offline_shell": True,
            "highlight": {"text": "", "is_key": False},
            "back": "/",
            "section_title_action": "#",
            "subsection_title_action": "#",
            "key_action": "#",
            "delete_action": "#",
        },
    )


@app.get("/offline/highlight-title/{level}")
def offline_highlight_title_shell(request: Request, level: str):
    if level not in ("section", "subsection"):
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request,
        "highlight_title.html",
        {
            "nav": "home",
            "offline_shell": True,
            "label": "Section title" if level == "section" else "Subsection title",
            "text": "",
            "title": "",
            "back": "/",
            "save_action": "#",
        },
    )


@app.get("/sw.js")
def service_worker():
    return FileResponse(
        APP_DIR / "static" / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(
        APP_DIR / "static" / "manifest.webmanifest",
        media_type="application/manifest+json",
    )


@app.get("/health")
def health():
    database_path()
    return {"ok": True, "sha": git_sha()}


@app.post("/diag")
async def diag_events(request: Request):
    """The phone's breadcrumbs: what each page did, sent on a later page load."""
    body = await request.body()
    if len(body) > diag.MAX_BODY_BYTES:
        return Response(status_code=413)
    try:
        batch = json.loads(body)
    except ValueError:
        return Response(status_code=400)
    if not isinstance(batch, list):
        return Response(status_code=400)
    diag.record_events(batch)
    return {"ok": True}


def _clock(millis: int) -> str:
    if millis <= 0:
        return "--:--:--"
    return datetime.fromtimestamp(millis / 1000, UTC).strftime("%H:%M:%S.%f")[:-3]


@app.get("/diagnostics")
def diagnostics_page(request: Request, fmt: str | None = Query(None, alias="format")):
    snapshot = diag.snapshot()
    if fmt == "json":
        return snapshot
    lines = [
        f"{_clock(e['t'])}  {e['l'] or '-':5}  {e['e']:<12} {e['p']:<16} {e['d']}"
        for e in reversed(snapshot["events"])
    ]
    served = [
        f"{r['at']}  {r['method']:<4} {r['path']:<28} {r['status']}  {r['ms']}ms  busy={r['busy']}"
        for r in reversed(snapshot["requests"])
    ]
    fetched = [
        f"{f['at']}  {f['url']}  {f['outcome']}"
        for f in reversed(snapshot["page_fetches"])
    ]
    return templates.TemplateResponse(
        request,
        "diagnostics.html",
        {
            "nav": "home",
            "started_at": snapshot["started_at"],
            "uptime_s": snapshot["uptime_s"],
            "system": snapshot["system"],
            "event_lines": lines[:300],
            "request_lines": served[:150],
            "page_fetch_lines": fetched,
        },
    )


@app.get("/favicon.ico")
def favicon():
    return RedirectResponse("/static/favicon.svg")


def _feed_query(
    feed_url: str, title: str, item_count: int, backfill: str = ""
) -> str:
    return urlencode(
        {
            "feed_url": feed_url,
            "title": title,
            "item_count": str(item_count),
            "backfill": backfill,
        }
    )


def _chooser_lists(conn) -> list[tuple[str, str, str]]:
    return [
        (
            row["slug"],
            row["name"],
            TIMED_NOTE if row["slug"] == "news" else UNTIMED_NOTE,
        )
        for row in all_lists(conn)
    ]


def _continue_after_list(
    request: Request,
    *,
    feed_url: str,
    title: str,
    item_count: int,
    backfill_raw: str,
    list_slug: str | None,
):
    if not list_slug:
        return _commit_source(
            request,
            feed_url=feed_url,
            title=title,
            list_slug=None,
            window=None,
            backfill_raw=backfill_raw,
        )
    conn = connect()
    try:
        init_db(conn)
        named = get_list(conn, list_slug)
    finally:
        conn.close()
    if named is None:
        return RedirectResponse(
            f"/sources/add/list?{_feed_query(feed_url, title, item_count, backfill_raw)}",
            status_code=303,
        )
    if list_slug == "news":
        query = urlencode(
            {
                "feed_url": feed_url,
                "title": title,
                "item_count": str(item_count),
                "backfill": backfill_raw,
                "list_slug": list_slug,
            }
        )
        return RedirectResponse(f"/sources/add/window?{query}", status_code=303)
    return _commit_source(
        request,
        feed_url=feed_url,
        title=title,
        list_slug=list_slug,
        window=None,
        backfill_raw=backfill_raw,
    )


def _apply_source_list(source_id: str, list_slug: str):
    if list_slug == "news":
        return RedirectResponse(f"/sources/{source_id}/window", status_code=303)
    conn = connect()
    try:
        init_db(conn)
        add_source_to_list(conn, source_id, list_slug, None)
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/sources/{source_id}?flash=Saved", status_code=303)


def _int_field(value, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _backfill_choice(choice: str, exact: str, item_count: int):
    if choice == "all":
        return None
    if choice == "5":
        return 5
    if choice == "1":
        return 1
    if choice == "exact":
        if not exact.strip():
            return False
        try:
            count = int(exact)
        except ValueError:
            return False
        if count < 1:
            return False
        if item_count:
            return min(count, item_count)
        return count
    return False


def _commit_source(
    request: Request,
    *,
    feed_url: str,
    title: str,
    list_slug: str | None,
    window: str | None,
    backfill_raw: str,
):
    backfill = int(backfill_raw) if backfill_raw else None
    conn = connect()
    try:
        init_db(conn)
        existing = find_source_by_feed_url(conn, feed_url)
        if existing is not None:
            conn.commit()
            return RedirectResponse(
                f"/sources/{existing['id']}?already=1", status_code=303
            )
        source_id = source_id_for(feed_url)
        insert_source(
            conn,
            source_id=source_id,
            kind=source_kind_for(feed_url),
            title=title or "RSS",
            feed_url=feed_url,
            backfill=backfill,
            auto_title=title or "RSS",
        )
        if list_slug:
            add_source_to_list(conn, source_id, list_slug, window)
        ingest_url(conn, feed_url, source_id, limit=backfill)
        conn.commit()
    except Exception:  # noqa: BLE001 - any add-source failure reports NO_FEED, not a 500
        conn.rollback()
        return add_source(request, error=NO_FEED, url=feed_url)
    finally:
        conn.close()
    return RedirectResponse(f"/sources/added/{source_id}", status_code=303)
