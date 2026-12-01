"""API + penyaji dashboard.

Jalankan:  python -m uvicorn app.main:app --reload
Buka:      http://127.0.0.1:8000
"""
from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from html import escape as html_escape
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import auth, core, db, explore_service, history, keyword_research, news, platforms, scheduler, users
from .categories import CATEGORIES, GPROP_LABELS, TIMEFRAMES
from .collector import DEMO_GEO, MockCollector, get_collector, target_geo
from .exporter import rows_to_csv
from .explore import ExploreError
from .timeutil import today_local

log = logging.getLogger("trendwatch.api")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
DEFAULT_GEO = os.environ.get("TRENDWATCH_GEO", "ID")
DEFAULT_SOURCE = os.environ.get("TRENDWATCH_SOURCE", "rss")  # 'rss' atau 'mock'

# Jeda minimal (detik) antar pengambilan dari Google per negara, agar tidak
# membanjiri sumber data (dan terkena pembatasan 429).
COLLECT_MIN_INTERVAL = float(os.environ.get("TRENDWATCH_COLLECT_MIN_INTERVAL", "300"))
_last_collect: dict[str, float] = {}


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    db.discovery_init()
    users.init()
    history.init()
    news.init()
    core.init()
    try:
        n = core.import_json()
        if n:
            log.info("Hasil keyword inti dimuat dari %s: %d topik", core.snapshot_path(), n)
    except Exception:  # berkas rusak tidak boleh mencegah aplikasi menyala
        log.exception("Gagal memuat hasil keyword inti")
    log.info("Database: %s (%d akun)", db.db_path(), users.count())
    stop_schedule = threading.Event()
    scheduler.start(stop_schedule)
    auth.seed_admin()
    csv_path = os.environ.get("TRENDWATCH_CSV", "data/snapshots.csv")
    if os.path.exists(csv_path):
        try:
            imported, skipped = db.import_csv(csv_path)
            log.info("Riwayat dimuat dari %s: %d baris (%d dilewati)", csv_path, imported, skipped)
        except Exception:  # CSV rusak tidak boleh mencegah aplikasi menyala
            log.exception("Gagal memuat %s", csv_path)
    try:
        loaded = db.discovery_import_csv(os.environ.get("TRENDWATCH_WATCHLIST_CSV", "data/watchlist.csv"),
                                         os.environ.get("TRENDWATCH_DISCOVERY_CSV", "data/discovery.csv"))
        if loaded["watchlist"] or loaded["discovery"]:
            log.info("Discovery dimuat dari CSV: %s", loaded)
    except Exception:  # CSV rusak tidak boleh mencegah aplikasi menyala
        log.exception("Gagal memuat CSV discovery")
    try:
        yield
    finally:
        stop_schedule.set()


app = FastAPI(title="Cerekey", lifespan=lifespan)


_PUBLIC_PATHS = {"/static/logo.png", "/static/mark.png", "/static/favicon.png", "/api/health", "/api/session", "/api/login", "/api/register", "/api/forgot", "/api/reset",
                 "/login", "/daftar", "/lupa", "/reset", "/static/style.css", "/robots.txt", "/sitemap.xml"}
_INDEXABLE_PATHS = {"/login", "/robots.txt", "/sitemap.xml"}


class LoginBody(BaseModel):
    email: str = ""
    password: str = ""
    next: str = "/"


class RegisterBody(BaseModel):
    invite: str = ""
    name: str = ""
    email: str = ""
    password: str = ""


class PasswordBody(BaseModel):
    current: str = ""
    new: str = ""


class ForgotBody(BaseModel):
    email: str = ""


class ResetBody(BaseModel):
    token: str = ""
    password: str = ""


def _client_ip(request: Request) -> str:
    # Di belakang proxy, entri terakhir X-Forwarded-For ditambahkan proxy tepercaya; tanpa proxy dipakai alamat langsung.
    fwd = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    return fwd or (request.client.host if request.client else "?")


def _is_https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https"


def _require_admin(request: Request, action: str) -> None:
    if not auth.is_admin(request.state.user):
        raise HTTPException(403, f"Hanya admin yang bisa {action}.")


def _auth_error(exc: auth.AuthError) -> HTTPException:
    return HTTPException(exc.status, exc.message, headers={"Retry-After": str(exc.retry_after)} if exc.retry_after else None)


def _session_response(request: Request, user: dict, payload: dict | None = None) -> JSONResponse:
    resp = JSONResponse({"ok": True, **(payload or {})})
    resp.set_cookie(auth.COOKIE, auth.make_token(user), max_age=auth.session_seconds(), httponly=True,
                    samesite="lax", secure=_is_https(request), path="/")
    return resp


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Semua halaman dan API wajib login (kecuali jalur publik). Tanpa sesi: halaman dialihkan ke /login, API dijawab 401.
    Dimatikan hanya dengan TRENDWATCH_AUTH=off (pengembangan lokal). Pakai HTTPS agar kata sandi tidak terkirim polos."""
    request.state.user = auth.verify_token(request.cookies.get(auth.COOKIE)) if auth.enabled() else None
    if not auth.enabled() or request.url.path in _PUBLIC_PATHS or request.state.user:
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "Perlu login."}, status_code=401)
    target = request.url.path + (("?" + request.url.query) if request.url.query else "")
    return RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)


@app.middleware("http")
async def noindex_headers(request: Request, call_next):
    """Semua jalur selain halaman masuk, robots.txt, dan sitemap dilarang diindeks mesin pencari."""
    resp = await call_next(request)
    if request.url.path not in _INDEXABLE_PATHS and not request.url.path.startswith("/static/"):
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _site_url(request: Request) -> str:
    """Alamat dasar situs untuk canonical, robots.txt, dan sitemap (TRENDWATCH_BASE_URL bila diisi)."""
    env = (os.environ.get("TRENDWATCH_BASE_URL") or "").strip().rstrip("/")
    if env:
        return env
    return f"{'https' if _is_https(request) else 'http'}://{request.headers.get('host') or request.url.netloc}"


def _auth_page(request: Request, name: str = "login.html"):
    if not auth.enabled() or (request.state.user and name == "login.html" and request.url.path != "/reset"):
        return RedirectResponse("/", status_code=303)
    if name == "login.html" and request.url.path == "/login":
        html = (STATIC_DIR / name).read_text(encoding="utf-8").replace("__SITE__", _site_url(request))
        code = (os.environ.get("TRENDWATCH_GOOGLE_VERIFICATION") or "").strip()
        tag = f'<meta name="google-site-verification" content="{html_escape(code, quote=True)}">' if code else ""
        return Response(html.replace("<!--SEO_VERIFY-->", tag), media_type="text/html; charset=utf-8")
    return FileResponse(STATIC_DIR / name)


@app.get("/robots.txt")
def robots_txt(request: Request):
    """Hanya halaman masuk yang boleh diindeks; dashboard dan API ada di balik login."""
    body = ("User-agent: *\nAllow: /login\nDisallow: /api/\nDisallow: /p/\nDisallow: /akun\nDisallow: /daftar\nDisallow: /lupa\nDisallow: /reset\n"
            f"\nSitemap: {_site_url(request)}/sitemap.xml\n")
    return Response(body, media_type="text/plain; charset=utf-8")


@app.get("/sitemap.xml")
def sitemap_xml(request: Request):
    url = f"{_site_url(request)}/login"
    body = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"  <url><loc>{html_escape(url)}</loc></url>\n</urlset>\n")
    return Response(body, media_type="application/xml; charset=utf-8")


@app.get("/login")
@app.get("/daftar")
@app.get("/lupa")
@app.get("/reset")
def auth_pages(request: Request):
    return _auth_page(request)


@app.get("/akun")
def account_page():
    return FileResponse(STATIC_DIR / "akun.html")


@app.get("/api/session")
def api_session(request: Request):
    user = request.state.user
    return {"auth": auth.enabled(), "user": auth.public(user) if user else None}


@app.get("/api/auth-info")
def api_auth_info():
    return {"invite": auth.invite_required()}


@app.post("/api/register")
def api_register(body: RegisterBody, request: Request):
    if not auth.enabled():
        raise HTTPException(404, "Login tidak diaktifkan.")
    try:
        user = auth.register(body.name, body.email, body.password, _client_ip(request), body.invite)
    except auth.AuthError as exc:
        raise _auth_error(exc) from exc
    return _session_response(request, user, {"next": "/"})


@app.post("/api/login")
def api_login(body: LoginBody, request: Request):
    if not auth.enabled():
        raise HTTPException(404, "Login tidak diaktifkan.")
    try:
        user = auth.login(body.email, body.password, _client_ip(request))
    except auth.AuthError as exc:
        raise _auth_error(exc) from exc
    return _session_response(request, user, {"next": auth.safe_next(body.next)})


@app.post("/api/logout")
def api_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@app.post("/api/password")
def api_password(body: PasswordBody, request: Request):
    user = request.state.user
    if not user:
        raise HTTPException(401, "Perlu login.")
    try:
        fresh = auth.change_password(user, body.current, body.new)
    except auth.AuthError as exc:
        raise _auth_error(exc) from exc
    return _session_response(request, fresh)  # sesi lama tidak sah lagi; perangkat ini diberi sesi baru


@app.post("/api/forgot")
def api_forgot(body: ForgotBody, request: Request):
    try:
        auth.forgot(body.email, _client_ip(request), str(request.base_url))
    except auth.AuthError as exc:
        raise _auth_error(exc) from exc
    return {"ok": True, "message": "Jika email itu terdaftar, tautan untuk mengatur ulang kata sandi sudah dikirim."}


@app.post("/api/reset")
def api_reset(body: ResetBody):
    try:
        auth.reset(body.token, body.password)
    except auth.AuthError as exc:
        raise _auth_error(exc) from exc
    return {"ok": True}


def _geo(value: str) -> str:
    value = value.strip().upper()
    if not (len(value) == 2 and value.isalpha()):
        raise HTTPException(400, "Kode negara harus 2 huruf, contoh: ID")
    return value


@app.get("/api/health")
def health():
    return {"status": "ok", "source": DEFAULT_SOURCE, "geo": DEFAULT_GEO}


@app.get("/api/overview")
def api_overview(geo: str = DEFAULT_GEO):
    return db.overview(_geo(geo))


@app.get("/api/history")
def api_history(keyword: str, geo: str = DEFAULT_GEO, days: int = Query(30, ge=1, le=365)):
    return {"keyword": keyword, "points": db.history(_geo(geo), keyword, days)}


@app.get("/api/top")
def api_top(geo: str = DEFAULT_GEO, days: int = Query(7, ge=1, le=90),
            limit: int = Query(10, ge=1, le=50)):
    return {"days": days, "items": db.top_keywords(_geo(geo), days, limit)}


@app.get("/api/export.csv")
def api_export(geo: str = DEFAULT_GEO, days: int = Query(30, ge=1, le=3650)):
    """Unduh riwayat sebagai CSV (UTF-8 dengan BOM agar rapi di Excel)."""
    geo = _geo(geo)
    text = rows_to_csv(db.export_rows(geo=geo, days=days), sanitize=True)
    return Response(
        content="﻿" + text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="trendwatch-{geo}-{today_local().isoformat()}.csv"'},
    )


@app.post("/api/collect")
def api_collect(request: Request, geo: str = DEFAULT_GEO, source: str = DEFAULT_SOURCE):
    """Ambil data terbaru dari sumber, simpan ke database untuk hari ini.
    Sumber 'mock' selalu menulis ke geo demo (XX). Hanya admin."""
    _require_admin(request, "mengambil data dari sumber")
    try:
        collector = get_collector(source)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    geo = target_geo(_geo(geo), source)

    if source == "rss":
        wait = COLLECT_MIN_INTERVAL - (time.monotonic() - _last_collect.get(geo, -1e9))
        if wait > 0:
            raise HTTPException(429, f"Terlalu sering mengambil data. Coba lagi dalam {int(wait) + 1} detik.")
        _last_collect[geo] = time.monotonic()

    day = today_local()
    try:
        items = collector.fetch(geo, day)
    except Exception as exc:  # jaringan terblokir, feed berubah, dsb.
        log.warning("Pengambilan %s dari '%s' gagal: %s", geo, source, exc)
        raise HTTPException(502, f"Gagal mengambil data dari sumber '{source}': {exc}") from exc
    saved = db.save_items(geo, day, items)
    return {"geo": geo, "source": source, "saved": saved}


@app.post("/api/demo-seed")
def api_demo_seed(request: Request, days: int = Query(14, ge=1, le=60)):
    """Isi riwayat N hari ke belakang dengan data contoh di geo demo (XX),
    terpisah dari data nyata. Hanya admin."""
    _require_admin(request, "mengisi data contoh")
    collector = MockCollector()
    today = today_local()
    total = 0
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        total += db.save_items(DEMO_GEO, day, collector.fetch(DEMO_GEO, day))
    return {"geo": DEMO_GEO, "days": days, "saved": total}


@app.get("/api/categories")
def api_categories():
    """Pilihan untuk formulir Jelajah: kategori, rentang waktu, jenis pencarian."""
    return {
        "categories": [{"id": cid, "name": name} for cid, name in CATEGORIES],
        "timeframes": [{"value": v, "name": n} for v, n in TIMEFRAMES],
        "gprops": [{"value": v, "name": n} for v, n in GPROP_LABELS.items()],
        "limit": explore_service.KEYWORD_LIMIT,
    }


@app.get("/api/explore")
def api_explore(
    q: list[str] = Query(default=[]),
    geo: str = DEFAULT_GEO,
    cat: int = 0,
    period: str = Query("today 12-m", alias="time"),
    gprop: str = "",
    parts: str = "timeline,related,regions",
    demo: bool = False,
    refresh: bool = False,
):
    """Minat pencarian dari waktu ke waktu untuk keyword/kategori pilihan sendiri.

    geo kosong = seluruh dunia. demo=true memakai data contoh (bukan dari Google)."""
    try:
        params = explore_service.normalize_params(q, geo, cat, period, gprop, parts)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        return explore_service.run(params, demo=demo, refresh=refresh)
    except ExploreError as exc:
        log.warning("Jelajah gagal: %s", exc)
        detail = str(exc) + (f" Saran: {exc.hint}" if exc.hint else "")
        raise HTTPException(502, detail) from exc


@app.get("/api/explore/recent")
def api_explore_recent(limit: int = Query(8, ge=1, le=20)):
    return {"items": db.recent_searches(limit)}


@app.get("/api/booming")
def api_booming(
    topic: str = "",
    geo: str = DEFAULT_GEO,
    cat: int = 0,
    period: str = Query("now 7-d", alias="time"),
    gprop: str = "",
    limit: int = explore_service.BOOMING_DEFAULT_LIMIT,
    rising_only: bool = True,
    sub: bool = False,
    demo: bool = False,
    refresh: bool = False,
):
    """Pencarian yang sedang naik untuk satu topik (mis. 'bumn'), lengkap dengan persen kenaikan dan skor peluang.

    Diambil dari 'pencarian terkait yang sedang naik' Google Trends. Secara bawaan HANYA yang tercatat naik
    (jumlahnya bisa kurang dari ``limit``, bahkan nol); rising_only=false mengisi sisanya dengan yang populer.
    sub=true menandai pencarian turunan dari panel keyword (tidak masuk "Pencarian terakhir").
    demo=true memakai data contoh (bukan dari Google)."""
    try:
        params = explore_service.normalize_booming(topic, geo, cat, period, gprop, limit,
                                                   rising_only=rising_only, sub=sub)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        return explore_service.run_booming(params, demo=demo, refresh=refresh)
    except ExploreError as exc:
        log.warning("Booming gagal: %s", exc)
        detail = str(exc) + (f" Saran: {exc.hint}" if exc.hint else "")
        raise HTTPException(502, detail) from exc


@app.get("/api/keywords")
def api_keywords(
    seed: str = "",
    geo: str = DEFAULT_GEO,
    depth: str = "cepat",
    trends: bool = True,
    demo: bool = False,
    refresh: bool = False,
    kanal: str = "",
):
    """Riset keyword: satu seed menjadi puluhan sampai ratusan ide (saran Google + Google Trends) lengkap dengan
    maksud pencarian, tahap funnel, tren, skor, dan kelompok topik. Tanpa volume pencarian/KD (tidak tersedia gratis).

    depth=cepat memakai ±17 permintaan saran Google, depth=lengkap ±43. trends=false melewatkan Google Trends.
    kanal=youtube,bing menambah saran dari YouTube dan/atau Bing (gratis, +±17 permintaan per saluran)."""
    try:
        keyword_research.normalize(seed, geo, depth)
        channels = keyword_research.normalize_channels(kanal)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        return keyword_research.run_keywords(seed, geo, depth, with_trends=trends, demo=demo, refresh=refresh,
                                             channels=channels)
    except ExploreError as exc:
        log.warning("Riset keyword gagal: %s", exc)
        detail = str(exc) + (f" Saran: {exc.hint}" if exc.hint else "")
        raise HTTPException(502, detail) from exc


@app.get("/api/keywords/turunan")
def api_keyword_children(q: str = "", geo: str = DEFAULT_GEO, kanal: str = "", demo: bool = False,
                         refresh: bool = False):
    """Turunan satu keyword (mis. "cpns 2027" -> "jadwal cpns 2027"): saran pencarian yang memuat keyword itu."""
    try:
        keyword_research.normalize(q, geo, "cepat")
        channels = keyword_research.normalize_channels(kanal)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        return keyword_research.run_children(q, geo, channels=channels, demo=demo, refresh=refresh)
    except ExploreError as exc:
        log.warning("Turunan keyword gagal: %s", exc)
        raise HTTPException(502, str(exc) + (f" Saran: {exc.hint}" if exc.hint else "")) from exc


@app.get("/api/research")
def api_research(
    request: Request,
    topic: str = "",
    geo: str = DEFAULT_GEO,
    cat: int = 0,
    expand: int = Query(3, ge=0, le=explore_service.RESEARCH_MAX_EXPAND),
    demo: bool = False,
    refresh: bool = False,
):
    """Riset topik: gabungan 4 rentang waktu (24 jam sampai 90 hari) dan turunan keyword teratas.

    Otomatis pekerjaan manual di Google Trends. Satu riset memakai sekitar 4 + ``expand`` permintaan
    ke sumber data (hasil di-cache, jadi pengulangan cepat). ``refresh`` (abaikan cache) hanya untuk admin."""
    if refresh:
        _require_admin(request, "mengabaikan cache")
    try:
        explore_service.normalize_booming(topic, geo, cat, "now 7-d", "", 10)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        result = explore_service.run_research(topic, geo, cat, expand=expand, demo=demo, refresh=refresh)
    except ExploreError as exc:
        log.warning("Riset gagal: %s", exc)
        detail = str(exc) + (f" Saran: {exc.hint}" if exc.hint else "")
        raise HTTPException(502, detail) from exc
    if result.get("source") == "mock" or not result.get("geo"):
        return explore_service.finalize_research(result, {}, 0)
    counts, days = db.discovery_history_counts(result["topic"], result["geo"], result["category"],
                                               today_local().isoformat())
    return explore_service.finalize_research(result, counts, days)


@app.post("/api/research/save")
async def api_research_save(request: Request):
    """Simpan keyword hasil riset ke Daily Discovery (dan tambahkan topiknya ke Watchlist)."""
    body = await request.json()
    topic = str(body.get("topic", "")).strip()
    if not topic or len(topic) > 100:
        raise HTTPException(400, "Topik wajib diisi (maksimal 100 karakter).")
    if body.get("source") == "mock":
        raise HTTPException(400, "Data contoh tidak disimpan ke Daily Discovery.")
    if not str(body.get("geo", "")).strip():
        raise HTTPException(400, "Pilih satu negara (bukan seluruh dunia) untuk menyimpan ke Daily Discovery.")
    geo = _geo(str(body.get("geo")))
    try:
        category = int(body.get("category", 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "Kategori tidak valid.") from None
    items = body.get("items")
    if not isinstance(items, list) or not 0 < len(items) <= 200:
        raise HTTPException(400, "Kirim 1 sampai 200 keyword untuk disimpan.")
    rows = []
    for it in items:
        if not isinstance(it, dict):
            raise HTTPException(400, "Format keyword tidak valid.")
        keyword = str(it.get("keyword", "")).strip()
        if not keyword or len(keyword) > 200:
            continue
        try:
            score = int(it.get("score") or 0)
        except (TypeError, ValueError):
            score = 0
        rising = bool(it.get("rising"))
        try:
            opp = max(0.0, min(100.0, float(it.get("opportunity"))))
        except (TypeError, ValueError):
            opp = None
        rows.append({"keyword": keyword, "source": "research",
                     "trend_category": "trending" if it.get("breakout") else ("emerging" if rising else "new_candidate"),
                     "interest_score": score if rising else None,
                     "trend_change": str(it.get("label") or "")[:40], "opportunity_score": opp})
    if not rows:
        raise HTTPException(400, "Tidak ada keyword yang valid untuk disimpan.")
    watch = db.watchlist_add(topic, geo, category)
    saved = db.discovery_save(watch["id"], today_local().isoformat(), rows)
    return {"topic_id": watch["id"], "topic": watch["topic"], "saved": saved}


@app.get("/api/booming/recent")
def api_booming_recent(limit: int = Query(8, ge=1, le=20)):
    return {"items": db.recent_searches(limit, kind="booming")}



# ------------------------------------------------------------------
# Daily Keyword Discovery
# ------------------------------------------------------------------

@app.get("/api/watchlist")
def api_watchlist():
    return {"items": db.watchlist_list()}


@app.post("/api/watchlist")
async def api_watchlist_add(request: Request):
    body = await request.json()
    topic = str(body.get("topic", "")).strip()
    if not topic or len(topic) > 100:
        raise HTTPException(400, "Topik wajib diisi (maksimal 100 karakter).")
    geo = _geo(str(body.get("geo", DEFAULT_GEO)))
    try:
        category = int(body.get("category", 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "Kategori tidak valid.") from None
    return db.watchlist_add(topic, geo, category)


@app.patch("/api/watchlist/{topic_id}")
async def api_watchlist_toggle(topic_id: int, request: Request):
    body = await request.json()
    if not db.watchlist_set_active(topic_id, bool(body.get("active", True))):
        raise HTTPException(404, "Topik tidak ditemukan.")
    return {"ok": True}


@app.delete("/api/watchlist/{topic_id}")
def api_watchlist_delete(topic_id: int):
    if not db.watchlist_delete(topic_id):
        raise HTTPException(404, "Topik tidak ditemukan.")
    return {"ok": True}


@app.get("/api/discovery")
def api_discovery(limit: int = Query(200, ge=1, le=500)):
    return {"items": db.discovery_list(limit)}


@app.patch("/api/discovery/{candidate_id}")
async def api_discovery_status(candidate_id: int, request: Request):
    body = await request.json()
    status = str(body.get("status", "New"))
    allowed = {"New", "Saved", "Writing", "Published", "Rejected"}
    if status not in allowed:
        raise HTTPException(400, "Status tidak valid.")
    if not db.discovery_set_status(candidate_id, status):
        raise HTTPException(404, "Keyword tidak ditemukan.")
    return {"ok": True}


@app.post("/api/discovery/run")
def api_discovery_run(request: Request, refresh: bool = False):
    """Run discovery now for active watchlist topics; partial topic failures are retained. Hanya admin."""
    _require_admin(request, "menjalankan discovery")
    from datetime import date
    topics = [x for x in db.watchlist_list() if x["is_active"]]
    if not topics:
        raise HTTPException(400, "Tambahkan minimal satu topik ke Watchlist terlebih dahulu.")
    report = {"topics_checked": 0, "saved": 0, "errors": []}
    day = today_local().isoformat()
    for item in topics:
        report["topics_checked"] += 1
        try:
            params = explore_service.normalize_booming(
                item["topic"], item["geo"], item["category"], "now 7-d", "", 20
            )
            result = explore_service.run_booming(params, refresh=refresh)
            rows = []
            for candidate in result.get("items", []):
                rising = candidate.get("kind") == "naik"
                breakout = bool(candidate.get("breakout"))
                rows.append({
                    "keyword": candidate["query"],
                    "source": "related_queries",
                    "trend_category": "trending" if breakout else ("emerging" if rising else "new_candidate"),
                    "interest_score": candidate.get("value"),
                    "trend_change": candidate.get("label"),
                    "opportunity_score": None,
                })
            report["saved"] += db.discovery_save(item["id"], day, rows)
        except Exception as exc:
            log.warning("Discovery topik '%s' gagal: %s", item["topic"], exc)
            report["errors"].append({"topic": item["topic"], "error": str(exc)})
    return report


# ------------------------------------------------------------------
# Platform: pilih platform, dashboard per platform, berita, riwayat keyword
# ------------------------------------------------------------------

class HistoryBody(BaseModel):
    keyword: str = ""
    status: str = ""
    seed: str = ""
    geo: str = ""


def _platform(slug: str) -> platforms.Platform:
    p = platforms.get(slug)
    if not p:
        raise HTTPException(404, "Platform tidak ditemukan.")
    return p


@app.get("/api/platforms")
def api_platforms():
    return {"items": [platforms.public(p) for p in platforms.PLATFORMS]}


@app.get("/api/platforms/{slug}/berita")
def api_platform_news(slug: str, refresh: bool = False):
    """Berita terbaru platform ini dari Google Berita (kata cari: lihat app/platforms.py). Diperbarui otomatis tiap beberapa jam."""
    p = _platform(slug)
    try:
        result = news.get_news(p.news, refresh=refresh)
    except news.NewsError as exc:
        log.warning("Berita '%s' gagal: %s", p.news, exc)
        raise HTTPException(502, str(exc)) from exc
    return {"platform": p.slug, **result}


@app.get("/api/platforms/{slug}/inti")
def api_core_list(slug: str):
    """Keyword inti platform ini: tiap keyword inti diriset otomatis dan hasil terakhirnya (turunan + kenaikan) dibaca di sini."""
    p = _platform(slug)
    return {"platform": p.slug, **core.listing(p.slug)}


@app.post("/api/platforms/{slug}/inti/refresh")
def api_core_refresh(slug: str, request: Request, demo: bool = False):
    """Mulai riset ulang semua keyword inti platform ini di latar belakang (progres ada di GET .../inti, meta.job).
    demo=true mengisi data contoh, bukan dari Google. Hanya admin."""
    _require_admin(request, "memperbarui data dari Google")
    p = _platform(slug)
    try:
        job = core.start_refresh(p.slug, demo=demo)
    except core.CoreBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"platform": p.slug, "job": job}


@app.get("/api/platforms/{slug}/riwayat")
def api_history_list(slug: str, status: str = "", q: str = "", limit: int = Query(500, ge=1, le=1000)):
    p = _platform(slug)
    try:
        return {"platform": p.slug, **history.listing(p.slug, status, q, limit)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/platforms/{slug}/riwayat/status")
def api_history_statuses(slug: str):
    """Peta {keyword huruf kecil: status} untuk menandai hasil riset keyword di dashboard."""
    p = _platform(slug)
    return {"platform": p.slug, "items": history.statuses(p.slug)}


@app.put("/api/platforms/{slug}/riwayat")
def api_history_set(slug: str, body: HistoryBody, request: Request):
    """Tandai satu keyword 'dipakai' atau 'tidak' (menggantikan pilihan sebelumnya). Hanya admin."""
    _require_admin(request, "mengubah status keyword")
    p = _platform(slug)
    user = request.state.user or {}
    try:
        item = history.set_status(p.slug, body.keyword, body.status, seed=body.seed, geo=body.geo,
                                  user_id=user.get("id"), user_name=user.get("name", ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"platform": p.slug, "item": item}


@app.delete("/api/platforms/{slug}/riwayat")
def api_history_clear(slug: str, request: Request, keyword: str = ""):
    """Hapus pilihan satu keyword dari riwayat (kembali ke belum dipilih). Hanya admin."""
    _require_admin(request, "mengubah status keyword")
    p = _platform(slug)
    try:
        removed = history.clear(p.slug, keyword)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"platform": p.slug, "removed": removed}


@app.get("/")
def index():
    return RedirectResponse("/platform", status_code=303)


@app.get("/platform")
def platform_picker():
    return FileResponse(STATIC_DIR / "platform.html")


@app.get("/p/{slug}")
def platform_dashboard(slug: str):
    if not platforms.get(slug):
        return RedirectResponse("/platform", status_code=303)
    return FileResponse(STATIC_DIR / "dashboard.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
