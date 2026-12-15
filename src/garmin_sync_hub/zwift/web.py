"""Web pages and background jobs of the Zwift map module (mounted under /zwift)."""
from __future__ import annotations

import html
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader

from .. import retry, templating
from ..activity import ZWIFT_STATES
from ..auth import auth_enabled
from ..garmin_session import GarminAuthRequired, shared_session
from .config import EDITABLE, SCAN_INTERVALS, Config
from .preview import summarize
from .service import Service, zwift_name
from .store import Store
from .zwift_api import ZwiftClient

log = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
_env = templating.register(Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True))

# Same labels and colors as the Activity feed: status -> (label, state).
STATUS_STATES = ZWIFT_STATES
STATUS_LABELS = {status: label for status, (label, _state) in ZWIFT_STATES.items()}

# Filter tabs of the Pairs page: key -> (label, statuses).
PAIR_FILTERS = {
    "all": ("All", None),
    "waiting": ("Not synced", ("detected", "simulated", "queued", "running")),
    "merged": ("Merged", ("merged",)),
    "failed": ("Failed", ("failed",)),
    "ignored": ("Ignored or restored", ("ignored", "restored")),
}
BUSY = ("running", "queued")
PAGE_SIZE = 10  # cards per page, like Liftosaur → Workouts


def filter_pairs(rows: list[dict], key: str) -> list[dict]:
    statuses = PAIR_FILTERS.get(key, PAIR_FILTERS["all"])[1]
    return rows if statuses is None else [r for r in rows if r["status"] in statuses]

_PAIR_ACTIONS = ("/scan", "/merge-all", "/check", "/sync-now", "/sync")
_SETTINGS_ACTIONS = ("/login", "/logout", "/upload", "/rename-merged")
SETTINGS = "/settings#zwift"  # the Zwift account and file upload are in Settings → Zwift


def _render(name: str, request: Request, **ctx) -> HTMLResponse:
    ctx.setdefault("auth_enabled", auth_enabled())
    return HTMLResponse(_env.get_template(name).render(request=request, **ctx))


def svg_chart(name: str, points: list[tuple[float, float]], invert: bool = False) -> str:
    """Small line chart as inline SVG (x = minutes)."""
    w, h, pad = 640, 120, 4
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0, x1 = min(xs), max(xs) or 1
    y0, y1 = min(ys), max(ys)
    if y1 - y0 < 1e-9:
        y1 = y0 + 1

    def px(x: float, y: float) -> str:
        fx = pad + (x - x0) / ((x1 - x0) or 1) * (w - 2 * pad)
        fy = (y - y0) / (y1 - y0)
        fy = fy if invert else 1 - fy
        return f"{fx:.1f},{pad + fy * (h - 2 * pad):.1f}"

    line = " ".join(px(x, y) for x, y in points)
    fmt = (lambda v: f"{int(v)}:{int(v % 1 * 60):02d}") if name.startswith("Pace") else (lambda v: f"{v:.0f}")
    top, bottom = (y0, y1) if invert else (y1, y0)
    label = html.escape(name)
    return (
        f"<div class='chart'><div style='display:flex;justify-content:space-between'><b>{label}</b>"
        f"<span class='zw-msg'>{fmt(bottom)} – {fmt(top)}</span></div>"
        f"<svg viewBox='0 0 {w} {h}' preserveAspectRatio='none' role='img' aria-label='{label}'>"
        f"<polyline points='{line}' fill='none' stroke='var(--accent)' stroke-width='1.5' "
        "vector-effect='non-scaling-stroke'/></svg>"
        "<div class='zw-msg' style='display:flex;justify-content:space-between'><span>0 min</span>"
        f"<span>{x1:.0f} min</span></div></div>"
    )


def autosync_status(m: "ZwiftModule") -> str:
    """The line under the auto-scan switch: last and next scan (same macro as the other sources)."""
    if m.state.get("syncing"):
        return "Scanning now…"
    return templating.render_autosync_line(
        _env, m.cfg.auto_scan, m.state["last_scan"], m.state["next_scan"], templating.SCAN_OFF_HINT)


# Zwift started in 2014: "Check now", and the first automatic scan, look that far back.
HISTORY_START = datetime(2014, 1, 1, tzinfo=timezone.utc)


class ZwiftModule:
    """Everything the Zwift module needs at runtime: service, store, Zwift client, scheduler."""

    def __init__(self, cfg: Config | None = None):
        self.cfg = cfg or Config.load()
        self.garmin = shared_session()
        self.store = Store(self.cfg.db_path)
        self.service = Service(self.cfg, self.garmin, self.store)
        self.zwift = ZwiftClient(self.cfg.zwift_token_file)
        self._sync_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.state = {
            "last_error": None,
            "syncing": False,
            "last_scan": None,
            "next_scan": None,
            "upload_results": [],
            "rename_results": [],
            "zwift": {"running": False, "counts": None, "last": None, "error": None,
                      "since": None, "finished_at": None},
        }
        self.router = self._build_router()

    # --- background work ----------------------------------------------------

    def zwift_sync(self, since: datetime) -> None:
        """Run a Zwift history sync; only one at a time."""
        zs = self.state["zwift"]
        if not self._sync_lock.acquire(blocking=False):
            return
        zs.update(running=True, error=None, since=since.date().isoformat(), counts=None, last=None)

        def progress(counts, message):
            zs.update(counts=dict(counts), last=message)
        try:
            zs["counts"] = self.service.sync_zwift(self.zwift, since, progress)
        except Exception as e:  # noqa: BLE001
            log.exception("Zwift sync failed")
            zs["error"] = str(e)
        finally:
            zs["running"] = False
            zs["finished_at"] = datetime.now(timezone.utc)
            self._sync_lock.release()

    # When the last scan that worked ran, kept across restarts: the next automatic scan starts there.
    def _scan_file(self):
        return self.cfg.data_dir / "zwift_scan.json"

    def last_ok_scan(self) -> datetime | None:
        try:
            return templating.fromiso(json.loads(self._scan_file().read_text()).get("last_ok"))
        except (OSError, ValueError, AttributeError):
            return None

    def _save_ok_scan(self, when: datetime) -> None:
        try:
            self._scan_file().parent.mkdir(parents=True, exist_ok=True)
            self._scan_file().write_text(json.dumps({"last_ok": when.isoformat(timespec="seconds")}))
        except OSError as e:
            log.warning("Could not save the time of the last Zwift scan: %s", e)

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self.cfg.auto_scan:
                self.run_scan()
            self._wait_for_next_scan()

    def run_scan(self, full: bool = False) -> bool:
        """One scan: find pairs and fetch the Zwift files; then, with auto-sync on, merge what was
        found. Automatic: since the last scan that worked (minus a margin), or the whole history
        the first time. full ("Check now"): the whole history. False when a scan is already running."""
        if not self._scan_lock.acquire(blocking=False):
            return False
        now = datetime.now(timezone.utc)
        self.state["last_scan"] = now
        self.state["syncing"] = True
        try:
            if not self.garmin.has_tokens():
                return True
            since = HISTORY_START if full else (templating.scan_since(self.last_ok_scan()) or HISTORY_START)
            self.service.scan(days=(now - since).days + 1)
            if self.zwift.connected() and self.cfg.zwift_auto_sync:
                self.zwift_sync(since)
            self._save_ok_scan(now)
            self.service.merge_pending()  # only when auto-sync is on
            self.state["last_error"] = None
        except Exception as e:  # noqa: BLE001
            log.exception("Zwift scan failed")
            self.state["last_error"] = str(e)
        finally:
            self.state["syncing"] = False
            self._scan_lock.release()
        return True

    def check_now(self) -> bool:
        """Check now: scan the whole history in the background. New pairs show up as not synced
        (merged too with auto-sync on). False when a scan is already running."""
        if self._scan_lock.locked():
            return False
        threading.Thread(target=self.run_scan, kwargs={"full": True}, name="zwift-check-now", daemon=True).start()
        return True

    def _due(self) -> datetime | None:
        """When the next automatic scan runs, or None when auto-scan is off."""
        if not self.cfg.auto_scan:
            return None
        last = self.state["last_scan"]
        if last is None:
            return datetime.now(timezone.utc)
        return last + timedelta(minutes=self.cfg.scan_interval_minutes)

    def _wait_for_next_scan(self) -> None:
        """Sleep until the next scan is due; settings changes wake the loop up."""
        while not self._stop.is_set():
            due = self._due()
            self.state["next_scan"] = due
            timeout = None if due is None else max(0.0, (due - datetime.now(timezone.utc)).total_seconds())
            if timeout == 0:
                return
            if not self._wake.wait(timeout):
                return  # time is up
            self._wake.clear()

    def settings_changed(self) -> None:
        """Apply new scan settings now instead of after the current wait."""
        self.state["next_scan"] = self._due()
        self._wake.set()

    def start(self) -> None:
        self._stop.clear()
        threading.Thread(target=self._loop, name="zwift-scan", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _run_bg(self, target_id: int, fn) -> None:
        self.store.set_status(target_id, "running", None)

        def job():
            try:
                fn(target_id)
            except Exception:  # noqa: BLE001 - status already recorded
                log.exception("Action on %s failed", target_id)
        threading.Thread(target=job, daemon=True).start()

    def summary(self) -> dict:
        """Counts for the dashboard."""
        rows = self.store.all()
        return {
            "waiting": sum(1 for r in rows if r["status"] in ("detected", "simulated")),
            "busy": sum(1 for r in rows if r["status"] in ("running", "queued")),
            "merged": sum(1 for r in rows if r["status"] == "merged"),
            "failed": sum(1 for r in rows if r["status"] == "failed"),
            "zwift_connected": self.zwift.connected(),
            "auto_merge": self.cfg.auto_merge,  # auto-sync: pairs found are merged without a click
            "auto_scan": self.cfg.auto_scan,
            "scan_interval_minutes": self.cfg.scan_interval_minutes,
            "last_scan": self.state["last_scan"],
            "next_scan": self.state["next_scan"],
            "last_error": self.state["last_error"],
            "syncing": self.state["syncing"],
        }

    # --- routes -------------------------------------------------------------

    def _build_router(self) -> APIRouter:
        router = APIRouter(prefix="/zwift")
        m = self

        for paths, target in ((_PAIR_ACTIONS, "/zwift"), (_SETTINGS_ACTIONS, SETTINGS)):
            for path in paths:
                router.add_api_route(path, lambda target=target: RedirectResponse(target, status_code=303),
                                     methods=["GET"], include_in_schema=False)

        def pair_ctx() -> dict:
            return {"status_labels": STATUS_LABELS, "status_states": STATUS_STATES,
                    "can_restore": m.service.can_restore, "auto_retry": m.cfg.auto_merge and m.cfg.auto_scan,
                    "max_attempts": retry.MAX_ATTEMPTS, "parse_time": retry.parse}

        def render_page(request: Request) -> HTMLResponse:
            all_rows = m.store.all()
            status = request.query_params.get("status", "all")
            if status not in PAIR_FILTERS:
                status = "all"
            rows = filter_pairs(all_rows, status)
            try:
                page = max(1, int(request.query_params.get("page", 1)))
            except ValueError:
                page = 1
            page_count = max(1, -(-len(rows) // PAGE_SIZE))
            page = min(page, page_count)
            rows = rows[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
            return _render(
                "zwift.html", request, cfg=m.cfg, rows=rows, busy=m.state["syncing"],
                total_pairs=len(all_rows), status_filter=status, page=page, page_count=page_count,
                filter_labels={k: label for k, (label, _s) in PAIR_FILTERS.items()},
                filter_counts={k: len(filter_pairs(all_rows, k)) for k in PAIR_FILTERS},
                waiting=sum(1 for r in all_rows if r["status"] in ("detected", "simulated")),
                merged=sum(1 for r in all_rows if r["status"] == "merged"), last_scan=m.state["last_scan"],
                garmin_connected=m.garmin.has_tokens(), zwift_connected=m.zwift.connected(),
                zs=m.state["zwift"], last_error=m.state["last_error"],
                scan_intervals=SCAN_INTERVALS, autosync_status=autosync_status(m),
                sync_line=templating.sync_line(m.cfg.auto_merge), **pair_ctx(),
            )

        def render_row(request: Request, target_id: int) -> HTMLResponse:
            row = m.store.get(target_id)
            if not row:
                raise HTTPException(404)
            return _render("partials/zwift_pair_row.html", request, r=row, **pair_ctx())

        @router.get("", response_class=HTMLResponse)
        def page(request: Request) -> HTMLResponse:
            return render_page(request)

        @router.get("/account")
        def account_page() -> RedirectResponse:
            """The old "History and files" page: the Zwift account and file upload are in Settings → Zwift."""
            return RedirectResponse(SETTINGS, status_code=303)

        @router.post("/check")
        def check(request: Request):
            """Check now: look for pairs over the whole history. Nothing changes on Garmin."""
            if not m.garmin.has_tokens():
                raise HTTPException(409, "Connect Garmin first (Settings → Garmin).")
            started = m.check_now()
            message = ("Checking your whole history: new pairs show up as not synced." if started
                       else "A Zwift check is already running.")
            if request.headers.get("HX-Request"):
                return HTMLResponse("", headers={**templating.notice_headers(message, "success" if started else "info"),
                                                 "HX-Refresh": "true"})
            return RedirectResponse("/zwift", status_code=303)

        # Before 1.6: "Sync now" (Overview) and "Sync history" (History and files) are now Check now.
        for old in ("/sync-now", "/sync"):
            router.add_api_route(old, check, methods=["POST"], include_in_schema=False)

        @router.post("/scan")
        def scan() -> RedirectResponse:
            try:
                m.service.scan()
                m.state["last_error"] = None
            except GarminAuthRequired:
                m.state["last_error"] = "Garmin is not connected"
            except Exception as e:  # noqa: BLE001
                m.state["last_error"] = str(e)
            return RedirectResponse("/zwift", status_code=303)

        @router.post("/merge-all")
        def merge_all() -> RedirectResponse:
            waiting = [r["target_id"] for r in m.store.all() if r["status"] in ("detected", "simulated")]
            for tid in waiting:
                m.store.set_status(tid, "queued", "Waiting for its turn")
            if waiting:
                threading.Thread(target=m.service.merge_all, daemon=True).start()
            return RedirectResponse("/zwift", status_code=303)

        @router.post("/settings")
        async def save_settings(request: Request) -> RedirectResponse:
            form = await request.form()
            # Checkboxes post "off" from a hidden input, then "on" when ticked: keep the last value.
            values = {name: form.getlist(name)[-1] for name in EDITABLE if form.getlist(name)}
            try:
                m.cfg.update(values)
                m.cfg.save()
            except (ValueError, OSError) as e:
                return RedirectResponse("/settings?" + urlencode({"error": f"Zwift settings not saved: {e}"}) + "#zwift", status_code=303)
            m.settings_changed()
            return RedirectResponse("/settings?saved=zwift#zwift", status_code=303)

        def save(values: dict) -> str | None:
            try:
                m.cfg.update(values)
                m.cfg.save()
            except (ValueError, OSError) as e:
                return f"<span class='state-failed'>{html.escape(str(e))}</span>"
            m.settings_changed()
            return None

        @router.post("/autoscan", response_class=HTMLResponse)
        def autoscan(enabled: str = Form("false"), interval: str = Form("")) -> HTMLResponse:
            """Auto-scan switch and interval: look for new pairs on a schedule."""
            values: dict = {"auto_scan": enabled}
            if interval:
                values["scan_interval_minutes"] = interval
            return HTMLResponse(save(values) or autosync_status(m))

        @router.post("/autosync", response_class=HTMLResponse)
        def autosync(enabled: str = Form("false")) -> HTMLResponse:
            """Auto-sync switch: merge the pairs a scan finds without a click."""
            error = save({"auto_merge": enabled})
            return HTMLResponse(error or templating.sync_line(m.cfg.auto_merge))

        @router.post("/upload")
        async def upload(files: list[UploadFile] = File(...)) -> RedirectResponse:
            """Zwift FIT files uploaded from Settings → Zwift (no Zwift account, or a Strava export)."""
            results = []
            for f in files[:200]:
                data = await f.read()
                try:
                    results.append(m.service.add_source_file(f.filename or "file.fit", data))
                except GarminAuthRequired:
                    results.append("Garmin is not connected")
                    break
                except Exception as e:  # noqa: BLE001
                    log.exception("Upload of %s failed", f.filename)
                    results.append(f"{f.filename}: error ({e})")
            m.state["upload_results"] = results
            return RedirectResponse(SETTINGS, status_code=303)

        @router.post("/rename-merged")
        def rename_merged() -> RedirectResponse:
            """Settings → Zwift: give merged activities their Zwift name (merges before 1.6.2)."""
            try:
                m.state["rename_results"] = m.service.rename_merged()
            except GarminAuthRequired:
                m.state["rename_results"] = ["Garmin is not connected"]
            except Exception as e:  # noqa: BLE001
                log.exception("Renaming merged activities failed")
                m.state["rename_results"] = [f"Error: {e}"]
            return RedirectResponse(SETTINGS, status_code=303)

        @router.post("/login")
        def zwift_login(email: str = Form(...), password: str = Form(...)) -> RedirectResponse:
            try:
                m.zwift.login(email, password)
            except Exception as e:  # noqa: BLE001
                return RedirectResponse("/settings?" + urlencode({"error": f"Zwift login refused: {e}"}) + "#zwift",
                                        status_code=303)
            return RedirectResponse("/settings?saved=zwift-connected#zwift", status_code=303)

        @router.post("/logout")
        def zwift_logout() -> RedirectResponse:
            m.zwift.logout()
            return RedirectResponse("/settings?saved=zwift-disconnected#zwift", status_code=303)

        @router.post("/pairs/{target_id}/{action}")
        def act(request: Request, target_id: int, action: str):
            if not m.store.get(target_id):
                raise HTTPException(404)
            if action == "simulate":
                m._run_bg(target_id, m.service.simulate)
            elif action == "merge":
                m._run_bg(target_id, m.service.merge)
            elif action == "ignore":
                m.service.ignore(target_id)
            elif action == "restore":
                if not m.service.can_restore(target_id):
                    raise HTTPException(409, "Only a merged pair with its backups can be restored")
                m._run_bg(target_id, m.service.restore)
            else:
                raise HTTPException(404)
            if request.headers.get("HX-Request"):
                return render_row(request, target_id)  # the row updates in place
            return RedirectResponse("/zwift", status_code=303)

        @router.get("/pairs/{target_id}/row", response_class=HTMLResponse)
        def pair_row(request: Request, target_id: int) -> HTMLResponse:
            return render_row(request, target_id)

        @router.get("/pairs/{target_id}/merged.fit")
        def download(target_id: int) -> FileResponse:
            path = m.cfg.backup_dir / str(target_id) / f"{target_id}_merged.fit"
            if not path.exists():
                raise HTTPException(404)
            return FileResponse(path, filename=f"{target_id}_merged.fit", media_type="application/octet-stream")

        @router.get("/pairs/{target_id}/preview", response_class=HTMLResponse)
        def preview(request: Request, target_id: int):
            """Map, stats and charts of the merged file, loaded into the pair's card when opened.
            Opened as a page (an old link): the Pairs page, on this pair's card."""
            row = m.store.get(target_id)
            if not row:
                raise HTTPException(404)
            if not request.headers.get("HX-Request"):
                return RedirectResponse(f"/zwift#pair-{target_id}", status_code=303)
            merged_name = zwift_name(row) if m.cfg.use_zwift_name else None
            path = m.cfg.backup_dir / str(target_id) / f"{target_id}_merged.fit"
            if not path.exists():
                return _render("partials/zwift_preview.html", request, row=row, has_file=False, pv=summarize_empty(),
                               charts=[], delete_source=m.cfg.delete_source, merged_name=merged_name)
            pv = summarize(path.read_bytes())
            charts = [svg_chart(n, pts, invert=n.startswith("Pace")) for n, pts in pv.series.items()]
            return _render("partials/zwift_preview.html", request, row=row, has_file=True, pv=pv, charts=charts,
                           delete_source=m.cfg.delete_source, merged_name=merged_name)

        return router


def summarize_empty():
    from .preview import Preview
    return Preview()
