"""The /v1 API (Starlette). Authentication = device token (Bearer) or web session (cookie + CSRF header). Every state-changing call takes an
Idempotency-Key. Errors: {"error": {"code", "message", "details"}}. Secrets are never put into a response except where documented as shown once."""
import asyncio
import json
import time
from collections import defaultdict, deque

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from . import config, door
from .auth import GwError, sha
from .db import iso
from .hub import Hub
from .strings import S
from .releases import ReleaseError

SAFE = ("GET", "HEAD", "OPTIONS")
MAX_BODY = 64 * 1024
COOKIE = "gw_session"


def jload(raw):
    """Parse a request body; anything but a JSON object is a 400, never a 500."""
    try:
        v = json.loads(raw) if raw and raw.strip() else {}
    except ValueError:
        raise GwError(400, "bad_json", "the body is not valid JSON")
    if not isinstance(v, dict):
        raise GwError(400, "bad_body", "a JSON object is required")
    return v


def err_response(e):
    return JSONResponse({"error": {"code": e.code, "message": e.message, "details": e.details}}, status_code=e.status, headers=e.headers)


_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")


def pause_text(date):
    """The sentence under a schedule that is switched off (Task 40)."""
    if date == "forever":
        return S["pz_off_forever"]
    return S["pz_off_until"].format(d="%d %s" % (int(date[8:10]), _MONTHS[int(date[5:7]) - 1]))


class App:
    def __init__(self, db, people, core, hub, sched, ha, clock=time.time, parental=None, filters=None, devices=None, releases=None, cameras=None):
        self.releases = releases
        self.cameras = cameras
        self.live_open = 0                                # live streams running now (Task 34)
        self.live_keys = {}                               # (viewer, lens, quality) -> the open/running stream of that viewer: a new open replaces the old one (2026-11-17)
        self.live_refused = []                            # timestamps of refused/failed live opens (health.camera_live_refused_1h)
        self.hd = None                                    # Task 35b-4: the ONE running HD view {person, since, token, resp}; a second person gets 409 hd_busy
        self.door_hits = defaultdict(deque)               # (person+device, rate class) -> times of door requests (camera module limits)
        self.db, self.people, self.core, self.hub, self.sched, self.ha, self.clock = db, people, core, hub, sched, ha, clock
        self.parental, self.filters, self.devices = parental, filters, devices
        self.bad = defaultdict(deque)                    # failed bearer attempts per address

    # ── principal ─────────────────────────────────────────────────────────────
    def ip(self, request):
        return request.client.host if request.client else "?"

    def authenticate(self, request, csrf=True):
        """Returns the principal dict, or raises GwError 401/403/429. Task 34 / ADR 0009 amendment: a request that came through the PUBLIC door and whose route requires an app
        credential is refused for a WEB session (password + code): the internet only ever gets the app (device token or device-bound app session)."""
        p = self._authenticate(request, False)
        d = request.scope.get("portal_door")
        if d and d["auth"] == "app" and p.get("via") == "session" and not p.get("app"):
            raise GwError(403, "door_requires_app_session", "from the internet only the app may sign in")
        if csrf and p.get("via") == "session" and request.method not in SAFE:        # the CSRF rule, after the door rule (the door's refusal is the one reported)
            if not request.headers.get("x-csrf-token") or request.headers.get("x-csrf-token") != p["csrf"]:
                raise GwError(403, "csrf", "missing or wrong X-CSRF-Token")
        return p

    def _authenticate(self, request, csrf=True):
        """The credential check itself (see authenticate)."""
        ip = self.ip(request)
        now = self.clock()
        q = self.bad[ip]
        while q and q[0] < now - 300:
            q.popleft()
        h = request.headers.get("authorization", "")
        if h.lower().startswith("bearer "):
            if len(q) >= 30:
                raise GwError(429, "too_many_attempts", "too many failed attempts from this address", {"retry_after_s": 300}, {"Retry-After": "300"})
            p = self.people.phone_principal(h[7:].strip())
            if not p:
                q.append(now)
                raise GwError(401, "unauthorized", "invalid or revoked token", headers={"WWW-Authenticate": "Bearer"})
            p["ip"] = ip
            return p
        cookie = request.cookies.get(COOKIE)
        if cookie:
            p = self.people.session_principal(cookie)
            if p:
                p["ip"] = ip
                if csrf and request.method not in SAFE:
                    if not request.headers.get("x-csrf-token") or request.headers.get("x-csrf-token") != p["csrf"]:
                        raise GwError(403, "csrf", "missing or wrong X-CSRF-Token")
                return p
        raise GwError(401, "unauthorized", "authentication required")

    @staticmethod
    def need(principal, *roles):
        if principal["role"] not in roles:
            raise GwError(403, "forbidden", "your role may not do this", {"role": principal["role"]})

    @staticmethod
    def need_web(principal):
        """Task 30 / ADR 0009: minting devices, changing roles, the people list and (in the parental module) the filters and device management stay behind the
        web sign-in (password + TOTP), even for the admin. A session made by the app from its device token is refused: a stolen, unlocked phone must not be
        able to hand out more access."""
        if principal.get("app"):
            raise GwError(403, "web_login_required", "this action needs a web sign-in with password and code")

    async def body(self, request):
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise GwError(413, "too_large", "request body too large")
        try:
            return json.loads(raw) if raw.strip() else {}
        except ValueError:
            raise GwError(400, "bad_json", "the body is not valid JSON")

    # ── idempotency ───────────────────────────────────────────────────────────
    async def idem(self, request, principal, route, handler, required=True, body_bytes=b""):
        """Runs handler() -> (status, body); a repeat with the same Idempotency-Key returns the first result."""
        key = request.headers.get("idempotency-key")
        if not key:
            if required:
                raise GwError(400, "idempotency_key_required", "send an Idempotency-Key header (8-80 characters)")
            return await handler()
        if not 8 <= len(key) <= 80:
            raise GwError(400, "idempotency_key_invalid", "Idempotency-Key must be 8-80 characters")
        scope = "%s:%s" % (principal["person_id"], route)
        kh = sha(key)
        rh = sha(request.method + request.url.path + (request.url.query or "") + body_bytes.decode("utf-8", "replace"))
        self.db.x("DELETE FROM idem WHERE created<?", (self.clock() - config.IDEM_TTL_S,))
        row = self.db.q1("SELECT * FROM idem WHERE scope=? AND key_hash=?", (scope, kh))
        if row:
            if row["req_hash"] != rh:
                raise GwError(422, "idempotency_conflict", "this Idempotency-Key was used for a different request")
            body = json.loads(row["response"])
            if isinstance(body, dict):
                body["replayed"] = True
            return row["status"], body
        status, body = await handler()
        if status < 500 and status != 429:
            self.db.x("INSERT OR IGNORE INTO idem(scope,key_hash,req_hash,status,response,created) VALUES (?,?,?,?,?,?)", (scope, kh, rh, status, json.dumps(body), self.clock()))
        return status, body

    # ── handlers ──────────────────────────────────────────────────────────────
    async def health(self, request):
        auth = request.headers.get("authorization") or request.cookies.get(COOKIE)
        if not auth:
            return JSONResponse({"status": "ok"})
        self.authenticate(request, csrf=False)
        ok, rows, _bad = self.db.verify_audit()
        sh = await self.sched.health()
        ha = self.ha.health()
        status = "ok" if ok and ha["link"] != "down" and sh["link"] == "ok" else "degraded"
        return JSONResponse({"status": status, "version": config.VERSION, "data_checksum": self.db.checksum(), "ha": ha,
                             "schedule_service": {"link": sh["link"], "in_sync": sh.get("in_sync")},
                             "probes": {"last_run_age_s": round(self.clock() - self.core.probe_ts, 1) if self.core.probe_ts else None},
                             "audit_chain": {"ok": ok, "rows": rows},
                             "filter_reverts": self.filters.recent_reverts() if self.filters else [],
                             "new_devices": self.people.recent_new_phones(),
                             "camera_outside_new": self.camera_outside_new(),
                             "camera_live_refused_1h": len([t for t in self.live_refused if self.clock() - t < 3600]),
                             "failed_logins_1h": self.people.failed_login_stats(),
                             "release": self.releases.health() if self.releases else None})

    def camera_outside_new(self, hours=48):
        """For the host watcher: devices whose FIRST camera call from outside the house happened in the last hours (one tier-B message each)."""
        rows = self.db.q("SELECT c.phone_id, c.first_ts, p.name AS pname, ph.label AS label FROM camera_outside c JOIN people p ON p.id=c.person_id "
                         "LEFT JOIN phones ph ON ph.id=c.phone_id WHERE c.first_ts>? ORDER BY c.first_ts", (self.clock() - hours * 3600,))
        return [{"id": r["phone_id"], "person": r["pname"], "device": r["label"], "first_at": iso(r["first_ts"])} for r in rows]

    async def login(self, request):
        b = await self.body(request)
        if not isinstance(b, dict) or not isinstance(b.get("username"), str) or not isinstance(b.get("password"), str):
            raise GwError(400, "bad_body", "username and password are required")
        raw, sess = self.people.login(b["username"], b["password"], b.get("totp"), self.ip(request))
        r = JSONResponse(sess)
        r.set_cookie(COOKIE, raw, httponly=True, secure=True, samesite="strict", max_age=config.SESSION_ABS_S, path="/")
        return r

    async def logout(self, request):
        p = self.authenticate(request)
        self.people.logout(p)
        r = Response(status_code=204)
        r.delete_cookie(COOKIE, path="/")
        return r

    async def session(self, request):
        p = self.authenticate(request, csrf=False)
        if p["via"] != "session":
            raise GwError(401, "unauthorized", "this endpoint is for web sessions")
        return JSONResponse(self.people.session_view(p["sid"]))

    async def app_login(self, request):
        """POST /v1/app/login: sign in ONCE from the app (name + password [+ TOTP]); returns the device token once. Same check as the web login."""
        b = await self.body(request)
        if not isinstance(b, dict) or not isinstance(b.get("username"), str) or not isinstance(b.get("password"), str) or not isinstance(b.get("device"), dict):
            raise GwError(400, "bad_body", "username, password and device are required")
        totp = b.get("totp")
        if totp is not None and not isinstance(totp, str):
            raise GwError(400, "bad_body", "totp must be a string")
        res = self.people.app_login(b["username"], b["password"], totp, b["device"], self.ip(request))
        return JSONResponse(res, status_code=201, headers={"Cache-Control": "no-store"})

    async def app_logout(self, request):
        """POST /v1/app/logout: revokes ONLY the calling device's own token (the one in the Authorization header)."""
        h = request.headers.get("authorization", "")
        if not h.lower().startswith("bearer "):
            raise GwError(401, "unauthorized", "a device token is required", headers={"WWW-Authenticate": "Bearer"})
        p = self.authenticate(request, csrf=False)
        self.people.app_logout(p)
        return Response(status_code=204)

    async def app_session(self, request):
        """POST /v1/app/session: the app (Bearer device token) gets a web session for its WebView. Only the token is accepted here."""
        h = request.headers.get("authorization", "")
        if not h.lower().startswith("bearer "):
            raise GwError(401, "unauthorized", "a device token is required", headers={"WWW-Authenticate": "Bearer"})
        p = self.authenticate(request, csrf=False)
        raw, sess = self.people.create_app_session(p, self.ip(request))
        r = JSONResponse(sess, headers={"Cache-Control": "no-store"})
        r.set_cookie(COOKIE, raw, httponly=True, secure=True, samesite="strict", max_age=config.SESSION_ABS_S, path="/")
        return r

    # ── Task 30c: the update channel (ADR 0010) ───────────────────────────────────────────────────────────────────────
    def authenticate_update(self, request):
        """The two update paths accept exactly: an UPDATE KEY (ukey_...), a device token, or an app/web session. Anonymous and wrong credentials get the SAME answer (401, same body)
        and count toward the same per-address failure limit as every other bearer. An update key is accepted nowhere else."""
        ip = self.ip(request)
        now = self.clock()
        q = self.bad[ip]
        while q and q[0] < now - 300:
            q.popleft()
        p = None
        h = request.headers.get("authorization", "")
        if h.lower().startswith("bearer "):
            if len(q) >= 30:
                raise GwError(429, "too_many_attempts", "too many failed attempts from this address", {"retry_after_s": 300}, {"Retry-After": "300"})
            tok = h[7:].strip()
            p = self.people.update_key_principal(tok) if tok.startswith(self.people.UKEY_PREFIX) else self.people.phone_principal(tok)
        elif request.cookies.get(COOKIE):
            p = self.people.session_principal(request.cookies.get(COOKIE))
        if not p:
            if h:
                q.append(now)
            raise GwError(401, "unauthorized", "authentication required", headers={"WWW-Authenticate": "Bearer"})
        p["ip"] = ip
        return p

    def _rel_err(self, e):
        status = {"not_found": 404, "not_pending": 409, "version_not_higher": 409, "file_mismatch": 409, "nothing_published": 409, "no_key": 503}.get(e.code, 422)
        return GwError(status, e.code, e.message)

    def _need_release_admin(self, request, csrf=True):
        p = self.authenticate(request, csrf=csrf)
        self.need(p, "admin")
        self.need_web(p)                                               # never from an app session: a stolen unlocked phone must not publish anything
        return p

    async def update_manifest(self, request):
        """GET /app/update.json: the current signed manifest, or {"schema":1,"update":false,"reason":"none"|"stopped"}. Update key, device token or session."""
        self.authenticate_update(request)
        m = self.releases.current_manifest()
        if m is None:
            body = {"schema": 1, "update": False, "reason": "stopped" if self.releases.stopped() else "none"}
        else:
            body = {**m, "update": True}
        return JSONResponse(body, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def update_apk(self, request):
        """GET /app/releases/{code}/app.apk: the bytes of the CURRENT published release only; the hash is recomputed on every request, a mismatch is not served."""
        p = self.authenticate_update(request)
        code = request.path_params["code"]
        path = self.releases.served_file(code)
        if not path:
            raise GwError(404, "not_found", "not found")
        self.db.audit("release_download", person=p["person_id"], phone=p.get("phone_id"), target=str(code), ip=p["ip"])
        return FileResponse(path, media_type="application/vnd.android.package-archive", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def update_key(self, request):
        """POST /v1/app/update-key: a phone that signed in before the channel existed gets its update key (device token only, no fingerprint is involved here: the app is unlocked)."""
        h = request.headers.get("authorization", "")
        if not h.lower().startswith("bearer ") or h[7:].strip().startswith(self.people.UKEY_PREFIX):
            raise GwError(401, "unauthorized", "a device token is required", headers={"WWW-Authenticate": "Bearer"})
        p = self.authenticate(request, csrf=False)
        return JSONResponse({"update_key": self.people.mint_update_key(p)}, status_code=201, headers={"Cache-Control": "no-store"})

    async def releases_list(self, request):
        self._need_release_admin(request, csrf=False)
        return JSONResponse({"releases": self.releases.list(), "stopped": self.releases.stopped(), "pinned_cert_sha256": self.releases.pinned_cert(), "health": self.releases.health()},
                            headers={"Cache-Control": "no-store"})

    async def release_publish(self, request):
        p = self._need_release_admin(request)
        b = await self.body(request)
        if not isinstance(b, dict) or set(b) - {"min_supported_version_code"}:
            raise GwError(400, "bad_body", "an object with an optional min_supported_version_code is required")
        code = request.path_params["code"]

        async def go():
            try:
                m = self.releases.publish(code, p, b.get("min_supported_version_code"))
            except ReleaseError as e:
                raise self._rel_err(e)
            return 200, {"published": code, "key_id": m["key_id"]}
        st, out = await self.idem(request, p, "release.publish:%d" % code, go, body_bytes=json.dumps(b, sort_keys=True).encode())
        return JSONResponse(out, status_code=st)

    async def release_stop(self, request):
        p = self._need_release_admin(request)
        self.releases.stop(p)
        return JSONResponse({"stopped": True})

    async def release_resume(self, request):
        p = self._need_release_admin(request)
        try:
            self.releases.resume(p)
        except ReleaseError as e:
            raise self._rel_err(e)
        return JSONResponse({"stopped": False})

    async def enrol(self, request):
        b = await self.body(request)
        if not isinstance(b, dict) or not isinstance(b.get("code"), str) or not isinstance(b.get("device"), dict):
            raise GwError(400, "bad_body", "code and device are required")
        res = self.people.enrol(b["code"], b["device"], self.ip(request))
        r = JSONResponse(res, status_code=201, headers={"Cache-Control": "no-store"})
        return r

    async def capabilities(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(self.core.capabilities(p))

    # people
    async def people_list(self, request):
        p = self.authenticate(request, csrf=False)
        self.need(p, "admin")
        self.need_web(p)
        return JSONResponse({"people": self.people.list()})

    async def people_create(self, request):
        p = self.authenticate(request)
        self.need(p, "admin")
        self.need_web(p)
        raw = await request.body()
        b = jload(raw)

        async def go():
            if not isinstance(b, dict) or set(b) - {"name", "role", "parent"}:
                raise GwError(422, "invalid_body", "name, role and optional parent are required")
            return 201, self.people.create(p, b.get("name"), b.get("role"), bool(b.get("parent", False)))
        st, body = await self.idem(request, p, "people.create", go, body_bytes=raw)
        return JSONResponse(body, status_code=st)

    async def people_patch(self, request):
        p = self.authenticate(request)
        self.need(p, "admin")
        self.need_web(p)
        raw = await request.body()
        b = jload(raw)
        pid = request.path_params["id"]

        async def go():
            return 200, self.people.patch(p, pid, b)
        st, body = await self.idem(request, p, "people.patch", go, required=False, body_bytes=raw)
        return JSONResponse(body, status_code=st)

    async def enrol_code_create(self, request):
        p = self.authenticate(request)
        self.need(p, "admin")
        self.need_web(p)
        pid = request.path_params["id"]

        async def go():
            import segno
            import io
            code, exp = self.people.create_enrolment_code(p, pid)
            from .auth import fmt_code
            payload = {"u": config.PUBLIC_URL, "c": fmt_code(code), "tailnet": ""}
            buf = io.BytesIO()
            segno.make(json.dumps(payload, separators=(",", ":")), error="m").save(buf, kind="svg", scale=4, border=2, dark="#000000", light="#ffffff", xmldecl=False, svgns=True, nl=False)
            return 201, {"code": fmt_code(code), "expires_at": iso(exp), "ttl_s": config.ENROL_TTL_S, "qr_payload": payload, "qr_svg": buf.getvalue().decode()}
        st, body = await self.idem(request, p, "enrol.create:" + pid, go)
        return JSONResponse(body, status_code=st, headers={"Cache-Control": "no-store"})

    async def setup_link_create(self, request):
        p = self.authenticate(request)
        self.need(p, "admin")
        self.need_web(p)
        pid = request.path_params["id"]

        async def go():
            raw, exp = self.people.create_setup_link(p, pid)
            return 201, {"url": "%s/setup/%s" % (config.PUBLIC_URL, raw), "expires_at": iso(exp)}
        st, body = await self.idem(request, p, "setup.create:" + pid, go)
        return JSONResponse(body, status_code=st, headers={"Cache-Control": "no-store"})

    async def phones_list(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse({"phones": self.people.phones(None if p["role"] == "admin" else p["person_id"])})

    async def phone_revoke(self, request):
        p = self.authenticate(request)
        pid = request.path_params["id"]
        if p.get("app") and pid != p.get("phone_id"):
            self.need_web(p)                                     # revoking ANOTHER device needs the web sign-in; the device itself may always sign itself out

        async def go():
            self.people.revoke_phone(p, pid)
            return 204, None
        st, body = await self.idem(request, p, "phone.revoke:" + pid, go)
        return Response(status_code=204)

    # devices
    async def devices_list(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse({"devices": await self.core.devices_view(p), "ha_link": self.ha.link})

    async def device_get(self, request):
        p = self.authenticate(request, csrf=False)
        did = request.path_params["id"]
        if did not in self.core.devices:
            raise GwError(404, "not_found", "no such device", {"id": did})
        return JSONResponse(await self.core.device_view(p, did))

    # timed runs (Task 29 Part 1)
    @staticmethod
    def _minutes_body(raw):
        b = jload(raw)
        m = b.get("minutes")
        if isinstance(m, bool) or not isinstance(m, int) or set(b) - {"minutes"}:
            raise GwError(400, "bad_body", "{\"minutes\": <whole number>} is required")
        return m

    async def device_run_start(self, request):
        p = self.authenticate(request)
        did = request.path_params["id"]
        raw = await request.body()
        minutes = self._minutes_body(raw)

        async def go():
            return 200, await self.core.start_run(p, did, minutes)
        st, body = await self.idem(request, p, "run.start:" + did, go, body_bytes=raw)
        return JSONResponse(body, status_code=st)

    async def device_run_extend(self, request):
        p = self.authenticate(request)
        did = request.path_params["id"]
        raw = await request.body()
        minutes = self._minutes_body(raw)

        async def go():
            return 200, await self.core.extend_run(p, did, minutes)
        st, body = await self.idem(request, p, "run.extend:" + did, go, body_bytes=raw)
        return JSONResponse(body, status_code=st)

    async def device_run_end(self, request):
        p = self.authenticate(request)
        did = request.path_params["id"]

        async def go():
            return 200, await self.core.end_run(p, did)
        st, body = await self.idem(request, p, "run.end:" + did, go)
        return JSONResponse(body, status_code=st)

    async def device_patch(self, request):
        p = self.authenticate(request)
        self.need(p, "admin")
        did = request.path_params["id"]
        raw = await request.body()
        b = jload(raw)
        return JSONResponse(await self.core.patch_device(p, did, b))

    async def device_switch(self, request):
        p = self.authenticate(request)
        did = request.path_params["id"]
        raw = await request.body()
        b = jload(raw)
        if not isinstance(b.get("on"), bool) or set(b) - {"on"}:
            raise GwError(400, "bad_body", "{\"on\": true|false} is required")

        async def go():
            return 200, await self.core.switch(p, did, b["on"])
        st, body = await self.idem(request, p, "switch:" + did, go, body_bytes=raw)
        return JSONResponse(body, status_code=st)

    # vacuums
    async def vacuums_list(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse({"vacuums": self.core.vacuums_view(p)})

    async def vac_action(self, request, action):
        p = self.authenticate(request)
        vid = request.path_params["id"]
        scenario = request.path_params.get("scenario")

        async def go():
            if action == "start":
                return 200, await self.core.start_scenario(p, vid, scenario)
            if action == "resume":
                return 200, await self.core.resume(p, vid)
            if action == "pause":
                return 200, await self.core.pause(p, vid)
            return 200, await self.core.dock(p, vid)
        st, body = await self.idem(request, p, "vac.%s:%s:%s" % (action, vid, scenario), go)
        return JSONResponse(body, status_code=st)

    async def vac_start(self, request):
        return await self.vac_action(request, "start")

    async def vac_resume(self, request):
        return await self.vac_action(request, "resume")

    async def vac_pause(self, request):
        return await self.vac_action(request, "pause")

    async def vac_dock(self, request):
        return await self.vac_action(request, "dock")

    # schedules (proxy)
    async def _sched_entity(self, sid):
        for e in await self.sched.entities():
            if e["id"] == sid and e["kind"] in ("plug", "vacuum_plan"):
                return e
        raise GwError(404, "not_found", "no such schedule", {"id": sid})

    @staticmethod
    def _srole(p):
        return "admin" if p["role"] == "admin" else "household"

    @staticmethod
    def _acting(p):
        return {"person": p["person_id"], "phone": p.get("phone_id") or "-"}

    def _can_edit(self, p, ent):
        return p["role"] == "admin" or (p["role"] == "household" and bool(ent.get("flags", {}).get("household_editable")))

    async def _proxy(self, p, method, path, *, body=None, headers=None, expect=(200,)):
        st, js, hd = await self.sched.call(method, path, self._srole(p), self._acting(p), body, headers)
        if st not in expect:
            raise self.sched.translate_error(st, js)
        return st, js, hd

    async def schedule_get(self, request):
        p = self.authenticate(request, csrf=False)
        sid = request.path_params["id"]
        ent = await self._sched_entity(sid)
        _st, js, hd = await self._proxy(p, "GET", "/v1/schedules/" + sid)
        js["can_edit"] = self._can_edit(p, ent)
        return JSONResponse(js, headers={"ETag": hd.get("ETag") or hd.get("etag") or '"%s"' % js.get("version")})

    async def schedule_put(self, request):
        p = self.authenticate(request)
        sid = request.path_params["id"]
        ent = await self._sched_entity(sid)
        if not self._can_edit(p, ent):
            raise GwError(403, "forbidden", "your role may not edit this schedule", {"schedule": sid})
        im = request.headers.get("if-match")
        if im is None:
            raise GwError(428, "precondition_required", "send If-Match with the ETag you read")
        raw = await request.body()
        b = jload(raw)

        async def go():
            try:
                _st, js, hd = await self._proxy(p, "PUT", "/v1/schedules/" + sid, body=b, headers={"If-Match": im})
            except GwError as e:
                self.db.audit("schedule_put", person=p["person_id"], phone=p.get("phone_id"), target=sid, after={"error": e.code}, ok=False, ip=p.get("ip"))
                raise
            self.db.audit("schedule_put", person=p["person_id"], phone=p.get("phone_id"), target=sid, after={"version": js.get("version"), "changed": js.get("changed")}, ip=p.get("ip"))
            js["can_edit"] = True
            return 200, {"__etag": hd.get("ETag") or hd.get("etag"), **js}
        st, body = await self.idem(request, p, "sched.put:" + sid, go, required=False, body_bytes=raw)
        etag = body.pop("__etag", None) if isinstance(body, dict) else None
        return JSONResponse(body, status_code=st, headers={"ETag": etag or '"%s"' % body.get("version")})

    async def schedule_preview(self, request):
        p = self.authenticate(request)
        sid = request.path_params["id"]
        ent = await self._sched_entity(sid)
        if not self._can_edit(p, ent):
            raise GwError(403, "forbidden", "your role may not edit this schedule", {"schedule": sid})
        _st, js, _ = await self._proxy(p, "POST", "/v1/schedules/%s/preview" % sid, body=await self.body(request))
        return JSONResponse(js)

    async def schedule_undo(self, request):
        p = self.authenticate(request)
        sid = request.path_params["id"]
        ent = await self._sched_entity(sid)
        if not self._can_edit(p, ent):
            raise GwError(403, "forbidden", "your role may not edit this schedule", {"schedule": sid})

        async def go():
            try:
                _st, js, hd = await self._proxy(p, "POST", "/v1/schedules/%s/undo" % sid)
            except GwError as e:
                self.db.audit("schedule_undo", person=p["person_id"], phone=p.get("phone_id"), target=sid, after={"error": e.code}, ok=False, ip=p.get("ip"))
                raise
            self.db.audit("schedule_undo", person=p["person_id"], phone=p.get("phone_id"), target=sid, after={"version": js.get("version")}, ip=p.get("ip"))
            js["can_edit"] = True
            return 200, js
        st, body = await self.idem(request, p, "sched.undo:" + sid, go, required=False)
        return JSONResponse(body, status_code=st, headers={"ETag": '"%s"' % body.get("version")})

    async def exceptions_list(self, request):
        p = self.authenticate(request, csrf=False)
        sid = request.path_params["id"]
        await self._sched_entity(sid)
        _st, js, _ = await self._proxy(p, "GET", "/v1/exceptions?entity=" + sid)
        return JSONResponse(js)

    async def exception_add(self, request):
        p = self.authenticate(request)
        sid = request.path_params["id"]
        ent = await self._sched_entity(sid)
        raw = await request.body()
        b = jload(raw)
        if isinstance(b, dict) and b.get("kind") == "pause":                  # Task 40: pausing a schedule is for every parent (it only ever prevents switching ON)
            self.need(p, "admin", "household")
        elif not self._can_edit(p, ent):
            raise GwError(403, "forbidden", "your role may not edit this schedule", {"schedule": sid})

        async def go():
            _st, js, _ = await self._proxy(p, "POST", "/v1/exceptions", body={**b, "entity_id": sid}, expect=(201,))
            self.db.audit("schedule_exception_add", person=p["person_id"], phone=p.get("phone_id"), target=sid, after={"kind": b.get("kind"), "id": js.get("id")}, ip=p.get("ip"))
            return 201, js
        st, body = await self.idem(request, p, "sched.xadd:" + sid, go, body_bytes=raw)
        return JSONResponse(body, status_code=st)

    async def pauses(self, p):
        """sid -> {"id", "date" (last paused day, or "forever"), "text"} of the ACTIVE pauses (Task 40). A service that does not answer shows no pause, never an error page."""
        out = {}
        try:
            st, js, _ = await self.sched.call("GET", "/v1/exceptions", self._srole(p), self._acting(p))
        except Exception:
            return out
        if st != 200:
            return out
        today = time.strftime("%Y-%m-%d", time.localtime())
        for x in js.get("exceptions", []):
            if x.get("kind") != "pause" or not x.get("date"):
                continue
            if x["date"] != "forever" and x["date"] < today:
                continue
            out[x["entity"]] = {"id": x["id"], "date": x["date"], "text": pause_text(x["date"])}
        return out

    async def exception_delete(self, request):
        p = self.authenticate(request)
        self.need(p, "admin", "household")
        xid = request.path_params["xid"]

        async def go():
            await self._proxy(p, "DELETE", "/v1/exceptions/" + xid, expect=(204,))
            self.db.audit("schedule_exception_delete", person=p["person_id"], phone=p.get("phone_id"), target=xid, ip=p.get("ip"))
            return 204, None
        await self.idem(request, p, "sched.xdel:" + xid, go)
        return Response(status_code=204)

    async def services(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse({"services": self.core.tiles(p)})

    async def audit(self, request):
        p = self.authenticate(request, csrf=False)
        qp = request.query_params
        try:
            limit = int(qp.get("limit", "50"))
            before = int(qp["before"]) if "before" in qp else None
        except ValueError:
            raise GwError(400, "bad_query", "limit and before must be integers")
        about = None if p["role"] == "admin" else p["person_id"]
        return JSONResponse({"audit": self.db.audit_rows(limit, before, qp.get("action"), qp.get("person") if p["role"] == "admin" else None, qp.get("device") if p["role"] == "admin" else None, about)})

    # ── parental control (Task 29 Part 2): the module owns no data, see parental.py ──
    def _pm(self):
        if not self.parental:
            raise GwError(404, "not_available", "the parental-control module is not configured")
        return self.parental

    def _paudit(self, p, action, target, after=None, ok=True):
        self.db.audit(action, person=p["person_id"], phone=p.get("phone_id"), target=target, after=after, ok=ok, ip=p.get("ip"))

    @staticmethod
    def _rules_body(b):
        if not isinstance(b, dict) or set(b) != {"rules"} or not isinstance(b["rules"], list):
            raise GwError(400, "bad_body", "an object with 'rules' (a list) is required")
        for r in b["rules"]:
            if isinstance(r, dict) and isinstance(r.get("opens"), list) and "maps" in r["opens"]:
                raise GwError(400, "maps_always_open", "Maps is always open: it has no window")
            if (not isinstance(r, dict) or set(r) != {"id", "days", "start", "end", "opens"} or not isinstance(r["id"], str) or not isinstance(r["days"], list)
                    or not isinstance(r["start"], str) or not isinstance(r["end"], str)
                    or not isinstance(r["opens"], list) or not r["opens"] or any(o not in ("youtube", "roblox", "minecraft") for o in r["opens"])):
                raise GwError(400, "bad_body", "every rule needs id, days, start, end and opens (youtube, roblox, minecraft)")
        return b

    async def p_children(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._pm().children(p))

    async def p_child(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._pm().child(p, request.path_params["id"]))

    async def p_windows_get(self, request):
        p = self.authenticate(request, csrf=False)
        js, etag = await self._pm().windows_get(p, request.path_params["id"])
        return JSONResponse(js, headers={"ETag": etag})

    async def p_windows_put(self, request):
        p = self.authenticate(request)
        cid = request.path_params["id"]
        im = request.headers.get("if-match")
        if im is None:
            raise GwError(428, "precondition_required", "send If-Match with the ETag you read")
        raw = await request.body()
        b = self._rules_body(jload(raw))

        async def go():
            try:
                js, etag = await self._pm().windows_put(p, cid, b, im)
            except GwError as e:
                self._paudit(p, "parental_windows_put", cid, {"error": e.code}, ok=False)
                raise
            self._paudit(p, "parental_windows_put", cid, {"version": js["version"], "changed": js.get("changed")})
            return 200, {"__etag": etag, **js}
        st, body = await self.idem(request, p, "par.win:" + cid, go, required=False, body_bytes=raw)
        etag = body.pop("__etag", None) if isinstance(body, dict) else None
        return JSONResponse(body, status_code=st, headers={"ETag": etag or '"%s"' % body.get("version")})

    async def p_windows_preview(self, request):
        p = self.authenticate(request)
        b = self._rules_body(jload(await request.body()))
        return JSONResponse(await self._pm().windows_preview(p, request.path_params["id"], b))

    async def p_windows_undo(self, request):
        p = self.authenticate(request)
        cid = request.path_params["id"]

        async def go():
            try:
                js, etag = await self._pm().windows_undo(p, cid)
            except GwError as e:
                self._paudit(p, "parental_windows_undo", cid, {"error": e.code}, ok=False)
                raise
            self._paudit(p, "parental_windows_undo", cid, {"version": js["version"]})
            return 200, {"__etag": etag, **js}
        st, body = await self.idem(request, p, "par.winundo:" + cid, go, required=False)
        etag = body.pop("__etag", None) if isinstance(body, dict) else None
        return JSONResponse(body, status_code=st, headers={"ETag": etag or '"%s"' % body.get("version")})

    async def p_exceptions_list(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._pm().exceptions_list(p, request.path_params["id"]))

    async def p_exception_grant(self, request):
        p = self.authenticate(request)
        cid = request.path_params["id"]
        raw = await request.body()
        b = jload(raw)
        if isinstance(b, dict) and b.get("target") == "maps":
            raise GwError(400, "maps_always_open", "Maps is always open: no exception is needed")
        if (set(b) - {"target", "minutes", "until_end_of_day"} or b.get("target") not in ("youtube", "roblox", "minecraft", "all", "block", "block_partial")
                or ("minutes" in b and (isinstance(b["minutes"], bool) or not isinstance(b["minutes"], int) or b["minutes"] < 1))
                or ("until_end_of_day" in b and not isinstance(b["until_end_of_day"], bool))):
            raise GwError(400, "bad_body", "target (youtube, roblox, minecraft, all, block, block_partial) and minutes or until_end_of_day are required")

        async def go():
            try:
                x = await self._pm().exception_grant(p, cid, b)
            except GwError as e:
                self._paudit(p, "parental_exception_grant", cid, {"target": b["target"], "error": e.code}, ok=False)
                raise
            self._paudit(p, "parental_exception_grant", cid, {"target": b["target"], "expires_at": x["expires_at"], "id": x["id"]})
            return 201, x
        st, body = await self.idem(request, p, "par.xadd:" + cid, go, body_bytes=raw)
        return JSONResponse(body, status_code=st)

    async def p_exception_cancel(self, request):
        p = self.authenticate(request)
        cid, xid = request.path_params["id"], request.path_params["xid"]

        async def go():
            try:
                await self._pm().exception_cancel(p, cid, xid)
            except GwError as e:
                self._paudit(p, "parental_exception_cancel", cid, {"id": xid, "error": e.code}, ok=False)
                raise
            self._paudit(p, "parental_exception_cancel", cid, {"id": xid})
            return 204, None
        await self.idem(request, p, "par.xdel:" + xid, go)
        return Response(status_code=204)

    async def p_activity(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._pm().activity(p, request.path_params["id"], request.query_params))

    async def p_domains_get(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._pm().domains_get(p, request.path_params["id"]))

    async def p_domain_add(self, request):
        p = self.authenticate(request)
        cid = request.path_params["id"]
        raw = await request.body()
        b = jload(raw)
        if set(b) != {"kind", "domain"} or b["kind"] not in ("allow", "deny") or not isinstance(b["domain"], str) or len(b["domain"]) > 253:
            raise GwError(400, "bad_body", "kind (allow or deny) and domain are required")

        async def go():
            try:
                js = await self._pm().domain_add(p, cid, b)
            except GwError as e:
                self._paudit(p, "parental_domain_add", cid, {"kind": b["kind"], "domain": b["domain"][:120], "error": e.code}, ok=False)
                raise
            self._paudit(p, "parental_domain_add", cid, {"kind": b["kind"], "domain": b["domain"][:120]})
            return 200, js
        st, body = await self.idem(request, p, "par.dadd:" + cid, go, body_bytes=raw)
        return JSONResponse(body, status_code=st)

    async def p_domain_remove(self, request):
        p = self.authenticate(request)
        cid = request.path_params["id"]
        kind, domain = request.query_params.get("kind"), request.query_params.get("domain")
        if kind not in ("allow", "deny") or not domain or len(domain) > 253:
            raise GwError(400, "bad_query", "kind (allow or deny) and domain are required")

        async def go():
            try:
                js = await self._pm().domain_remove(p, cid, kind, domain)
            except GwError as e:
                self._paudit(p, "parental_domain_remove", cid, {"kind": kind, "domain": domain[:120], "error": e.code}, ok=False)
                raise
            self._paudit(p, "parental_domain_remove", cid, {"kind": kind, "domain": domain[:120]})
            return 200, js
        st, body = await self.idem(request, p, "par.ddel:" + cid, go)
        return JSONResponse(body, status_code=st)

    async def p_domain_undo(self, request):
        p = self.authenticate(request)
        cid = request.path_params["id"]

        async def go():
            try:
                js = await self._pm().domain_undo(p, cid)
            except GwError as e:
                self._paudit(p, "parental_domain_undo", cid, {"error": e.code}, ok=False)
                raise
            self._paudit(p, "parental_domain_undo", cid)
            return 200, js
        st, body = await self.idem(request, p, "par.dundo:" + cid, go)
        return JSONResponse(body, status_code=st)

    # ── child devices: add / remove / restore / candidates / checklist (Task 29b; admin only except the checklist) ──
    def _dv(self, p, admin=True):
        self._pm()._need(p, admin=admin)
        if not getattr(self, "devices", None):
            raise GwError(404, "not_available", "the device module is not configured")
        return self.devices

    async def p_candidates(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._dv(p).candidates(p))

    async def p_child_add(self, request):
        p = self.authenticate(request)
        dv = self._dv(p)
        raw = await request.body()
        b = jload(raw)
        if (set(b) - {"name", "device_label", "ip", "mac", "icon", "template"} or not isinstance(b.get("name"), str) or not isinstance(b.get("ip"), str)
                or any(k in b and not isinstance(b[k], str) for k in ("device_label", "mac", "icon", "template"))
                or b.get("icon", "other") not in ("phone", "tablet", "laptop", "console", "tv", "other")):
            raise GwError(400, "bad_body", "name and ip are required; optional device_label, mac, icon (phone, tablet, laptop, console, tv, other), template (closed or copy:<id>)")
        body = {"name": b["name"], "ip": b["ip"], "mac": b.get("mac", ""), "label": b.get("device_label", ""), "icon": b.get("icon", "other"), "template": b.get("template", "closed")}

        async def go():
            return 200, await dv.add(p, body)
        st, out = await self.idem(request, p, "par.cadd", go, body_bytes=raw)
        return JSONResponse(out, status_code=st)

    async def p_child_patch(self, request):
        p = self.authenticate(request)
        raw = await request.body()
        b = jload(raw)
        if not isinstance(b, dict) or not b or set(b) - {"display_name", "icon"} or any(not isinstance(v, str) for v in b.values()):
            raise GwError(400, "bad_body", "an object with display_name and/or icon (strings) is required")
        out = await self._pm().child_display(p, request.path_params["id"], b)
        self._paudit(p, "parental_child_display", request.path_params["id"], {"display_name": out["display_name"][:40], "icon": out["icon"]})
        return JSONResponse(out)

    async def p_child_remove(self, request):
        p = self.authenticate(request)
        dv = self._dv(p)
        cid = request.path_params["id"]
        raw = await request.body()
        b = jload(raw)
        if set(b) != {"confirm"} or not isinstance(b["confirm"], str):
            raise GwError(400, "bad_body", "an object with confirm (the exact name of the device) is required")

        async def go():
            return 200, await dv.remove(p, cid, b)
        st, out = await self.idem(request, p, "par.cdel:" + cid, go, body_bytes=raw)
        return JSONResponse(out, status_code=st)

    async def p_removed_list(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._dv(p).removed(p))

    async def p_removed_restore(self, request):
        p = self.authenticate(request)
        dv = self._dv(p)
        rid = request.path_params["rid"]

        async def go():
            return 200, await dv.restore(p, rid)
        st, out = await self.idem(request, p, "par.crestore:" + rid, go)
        return JSONResponse(out, status_code=st)

    async def p_checklist(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._dv(p, admin=False).checklist(p, request.path_params["id"]))

    async def p_health(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._pm().health(p))

    # filter lists: admin only (and a parent)
    def _fl(self, p):
        self._pm()._need(p, admin=True)
        if not self.filters:
            raise GwError(404, "not_available", "the filter-list module is not configured")
        return self.filters

    async def fl_list(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._fl(p).view())

    async def fl_catalogue(self, request):
        p = self.authenticate(request, csrf=False)
        return JSONResponse(await self._fl(p).catalogue())

    async def _fl_change(self, request, p, route, fn, raw=b""):
        async def go():
            return 200, await fn()
        st, body = await self.idem(request, p, route, go, body_bytes=raw)
        return JSONResponse(body, status_code=st)

    async def fl_add(self, request):
        p = self.authenticate(request)
        f = self._fl(p)
        raw = await request.body()
        b = jload(raw)
        if (set(b) - {"catalogue_id", "url", "name", "confirm_large"} or any(k in b and not isinstance(b[k], str) for k in ("catalogue_id", "url", "name"))
                or ("confirm_large" in b and not isinstance(b["confirm_large"], bool))):
            raise GwError(400, "bad_body", "catalogue_id or url (and name, confirm_large) are required")
        return await self._fl_change(request, p, "fl.add", lambda: f.add(p, b), raw)

    async def fl_patch(self, request):
        p = self.authenticate(request)
        f = self._fl(p)
        lid = self._list_id(request)
        raw = await request.body()
        b = jload(raw)
        if not b or set(b) - {"enabled", "name"} or ("enabled" in b and not isinstance(b["enabled"], bool)) or ("name" in b and not isinstance(b["name"], str)):
            raise GwError(400, "bad_body", "enabled (true/false) and/or name are required")
        return await self._fl_change(request, p, "fl.patch:%d" % lid, lambda: f.patch(p, lid, b), raw)

    async def fl_remove(self, request):
        p = self.authenticate(request)
        f = self._fl(p)
        lid = self._list_id(request)
        return await self._fl_change(request, p, "fl.del:%d" % lid, lambda: f.remove(p, lid))

    async def fl_refresh(self, request):
        p = self.authenticate(request)
        f = self._fl(p)
        lid = self._list_id(request)
        raw = await request.body()
        b = jload(raw)
        if set(b) - {"confirm"} or ("confirm" in b and not isinstance(b["confirm"], bool)):
            raise GwError(400, "bad_body", "only confirm (true/false) is accepted")
        return await self._fl_change(request, p, "fl.refresh:%d" % lid, lambda: f.refresh(p, lid, bool(b.get("confirm"))), raw)

    async def fl_revert(self, request):
        p = self.authenticate(request)
        f = self._fl(p)
        lid = self._list_id(request)
        return await self._fl_change(request, p, "fl.revert:%d" % lid, lambda: f.revert(p, lid))

    @staticmethod
    def _list_id(request):
        try:
            return int(request.path_params["id"])
        except ValueError:
            raise GwError(404, "not_found", "no such list")

    # ── events ────────────────────────────────────────────────────────────────
    async def events(self, request):
        p = self.authenticate(request, csrf=False)
        key = p.get("phone_id") or ("s:" + p.get("sid", ""))
        last = request.headers.get("last-event-id")
        sid, q = self.hub.subscribe(key)
        replay = []
        if last and last.isdigit():
            replay = self.hub.since(int(last))

        async def gen():
            try:
                yield "retry: 3000\n\n"
                for ev in replay:
                    yield Hub.format(ev)
                yield ": connected\n\n"
                next_check = time.monotonic() + 8
                while True:
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=config.SSE_HEARTBEAT_S)
                    except asyncio.TimeoutError:
                        yield ": hb\n\n"
                        ev = ...
                    if ev is None:
                        return                                     # kicked: the token was revoked
                    if ev is not ...:
                        yield Hub.format(ev)
                    if time.monotonic() >= next_check:             # a revoked/expired credential closes the stream even when no event arrives
                        next_check = time.monotonic() + 8
                        if p["via"] == "device" and not self.people.phone_principal_valid(p["phone_id"]):
                            return
                        if p["via"] == "session" and not self.people.session_principal_raw_valid(p.get("sid")):
                            return
            finally:
                self.hub.unsubscribe(sid)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    # ── cameras (Task 34): the module owns no data and no login, see cameras.py. Household parents only (D5): Ivan and Dasha; children have no accounts. ──
    def _cam(self, request, csrf=False):
        p = self.authenticate(request, csrf=csrf)
        if not self.cameras or not self.cameras.enabled:
            raise GwError(404, "not_available", "the camera module is not configured")
        if p["role"] not in ("admin", "household") or not p.get("parent"):
            raise GwError(403, "forbidden", "the cameras are for the household's parents only", {"role": p["role"]})
        d = request.scope.get("portal_door")
        if d and p.get("phone_id"):                           # Task 34: the first camera call of a device from the internet is recorded; the host watcher announces it once (tier B)
            self.db.x("INSERT OR IGNORE INTO camera_outside(phone_id, person_id, first_ts) VALUES (?,?,?)", (p["phone_id"], p["person_id"], self.clock()))
        if d and d["rate"] in door.DOOR_LIMITS:               # from the internet the camera calls are counted per person and device (Caddy adds a per-IP zone in front)
            events, window = door.DOOR_LIMITS[d["rate"]]
            q = self.door_hits[(p["person_id"] + "/" + str(p.get("phone_id")), d["rate"])]
            now = self.clock()
            while q and q[0] < now - window:
                q.popleft()
            if len(q) >= events:
                raise GwError(429, "door_rate_limited", "too many requests from outside the house", {"retry_after_s": window}, {"Retry-After": str(window)})
            q.append(now)
        return p

    def _caudit(self, p, action, target, after=None, ok=True):
        self.db.audit(action, person=p["person_id"], phone=p.get("phone_id"), target=target, after=after, ok=ok, ip=p.get("ip"))

    async def cam_list(self, request):
        p = self._cam(request)
        self.cameras.warm()                                  # the page is opening: warm the three light sources now (Task: failover 2026-11-17)
        loop = asyncio.get_running_loop()
        h = await loop.run_in_executor(None, self.cameras.health)
        st = await loop.run_in_executor(None, self.cameras.status)
        ptz = bool(self.cameras.ptz_dir)                     # the route button: also through the door (ADR 0009 amendment D; parents only, audited, 6 starts per 10 min per device)
        return JSONResponse({"cameras": self.cameras.public_list(), "live": h["live"], "hd_available": config.CAMERA_HD_DOOR or not request.scope.get("portal_door"),
                             "ptz": {"available": ptz, "tours": config.CAMERA_PTZ_TOURS if ptz else []},
                             "archive": {"clips": h["archive_clips"], "bytes": h["archive_bytes"], "newest_clip": h["newest_clip"], "status": st}})

    def _hd_acquire(self, person):
        """ONE HD view at a time (the camera's Wi-Fi carries one main stream; Task 35b-4). The same person replaces his own earlier view (a reload, a second tab);
        another person gets 409 hd_busy; a lease older than a stream can live is taken over (a bug elsewhere must not lock HD for ever)."""
        h = self.hd
        if h and h["person"] != person and self.clock() - h["since"] < config.CAMERA_LIVE_MAX_S + 90:
            raise GwError(409, "hd_busy", "somebody else is watching the HD picture", {"since": int(h["since"])}, {"Retry-After": "30"})
        if h and h.get("resp") is not None:
            try:
                h["resp"].close()
            except Exception:  # noqa: BLE001
                pass
        token = object()
        self.hd = {"person": person, "since": self.clock(), "token": token, "resp": None}
        return token

    def _hd_release(self, token):
        if token is not None and self.hd and self.hd["token"] is token:
            self.hd = None

    async def cam_ptz_status(self, request):
        self._cam(request)
        if not self.cameras.ptz_dir:
            raise GwError(404, "not_available", "the camera route is not configured")
        return JSONResponse({"tours": config.CAMERA_PTZ_TOURS, **self.cameras.ptz_status()})

    async def cam_ptz_tour(self, request):
        p = self._cam(request, csrf=True)
        body = await self.body(request)
        tour = body.get("tour") if isinstance(body, dict) else None
        if not isinstance(tour, int) or isinstance(tour, bool):
            raise GwError(422, "invalid_tour", "tour must be a number")

        async def go():
            res = await asyncio.get_running_loop().run_in_executor(None, self.cameras.ptz_start, tour, p["person_id"], config.CAMERA_PTZ_TOURS)
            self._caudit(p, "camera_ptz", "tour%d" % tour)
            return 202, res
        st, res = await self.idem(request, p, "camera.ptz:%d" % tour, go)
        return JSONResponse(res, status_code=st)

    async def cam_snapshot(self, request):
        p = self._cam(request)
        cid = request.path_params["id"]
        self.cameras.get(cid)
        data = await asyncio.get_running_loop().run_in_executor(None, self.cameras.snapshot, cid)
        if self.cameras.audit_snapshot_due(p["person_id"], cid):
            self._caudit(p, "camera_snapshot", cid)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def cam_live(self, request):
        p = self._cam(request)
        cid = request.path_params["id"]
        codec = request.query_params.get("codec", "h264")
        quality = request.query_params.get("quality", "sub")
        self.cameras.get(cid)
        door = bool(request.scope.get("portal_door"))
        if quality == "hd" and door and (not config.CAMERA_HD_DOOR or codec != "h264"):       # ADR 0009 amendment C: only the 720p transcode goes out, never the camera's own main stream
            raise GwError(403, "hd_tailnet_only", "the full-quality picture is available at home or over Tailscale only")
        key = (p.get("phone_id") or p["person_id"], cid, quality)
        old = self.live_keys.get(key)
        if old:                                                                   # the same viewer asks for the same lens again (retry, reload, «Чётче» twice): the older one is dead weight
            old["dead"] = True
            if old.get("resp") is not None:
                try:
                    old["resp"].close()
                except Exception:  # noqa: BLE001
                    pass
        if self.live_open - (1 if old else 0) >= config.CAMERA_LIVE_MAX_STREAMS:
            self._refused("too_many_streams")
            raise GwError(429, "too_many_streams", "too many live views at once", {"max": config.CAMERA_LIVE_MAX_STREAMS}, {"Retry-After": "30"})
        token = self._hd_acquire(p["person_id"]) if quality == "hd" else None
        loop = asyncio.get_running_loop()
        entry = {"resp": None, "dead": False, "counted": True}
        self.live_keys[key] = entry
        self.live_open += 1

        def finish():                                                             # idempotent: the slot, the HD lease and the registry entry are given back exactly once
            if entry["counted"]:
                entry["counted"] = False
                self.live_open -= 1
                self._hd_release(token)
                if self.live_keys.get(key) is entry:
                    del self.live_keys[key]

        fut = loop.run_in_executor(None, self.cameras.open_live, cid, codec, quality)

        async def gone():
            while not await request.is_disconnected() and not entry["dead"]:
                await asyncio.sleep(0.4)
        watcher = asyncio.ensure_future(gone())
        try:
            await asyncio.wait({fut, watcher}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            watcher.cancel()
            finish()
            fut.add_done_callback(self._close_orphan)
            raise
        watcher.cancel()
        if not fut.done():                                                        # the client left (or was replaced) while the camera was still opening: free the slot NOW, close what the open produces
            finish()
            fut.add_done_callback(self._close_orphan)
            return Response(status_code=499)
        try:
            resp = fut.result()
        except BaseException as e:
            finish()
            if isinstance(e, GwError):
                self._refused(e.code)
            raise
        if entry["dead"]:
            finish()
            resp.close()
            return Response(status_code=499)
        entry["resp"] = resp
        if token is not None and self.hd and self.hd["token"] is token:
            self.hd["resp"] = resp
        self._caudit(p, "camera_live", cid, {"codec": codec, "quality": quality, "door": door})
        deadline = self.clock() + config.CAMERA_LIVE_MAX_S

        async def gen():
            try:
                while self.clock() < deadline:
                    chunk = await loop.run_in_executor(None, resp.read, 64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                finish()
                resp.close()                          # synchronous on purpose: an await here is cancelled together with the generator and the stream would leak
        return StreamingResponse(gen(), media_type="video/mp4", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @staticmethod
    def _close_orphan(fut):
        """A stream that finished opening after its client had gone: close it at once (it would otherwise hold go2rtc and the camera until its 31-minute reaper)."""
        try:
            if not fut.cancelled() and fut.exception() is None:
                fut.result().close()
        except Exception:  # noqa: BLE001
            pass

    def _refused(self, code):
        now = self.clock()
        self.live_refused = [t for t in self.live_refused if now - t < 3600] + [now]
        print("camera live refused: %s (open %d)" % (code, self.live_open), flush=True)

    async def cam_archive_days(self, request):
        self._cam(request)
        return JSONResponse({"days": await asyncio.get_running_loop().run_in_executor(None, self.cameras.days)})

    async def cam_archive_clips(self, request):
        self._cam(request)
        day = request.query_params.get("day", "")
        cid = request.query_params.get("camera") or None
        if len(day) != 10 or day[4] != "-" or day[7] != "-" or not day.replace("-", "").isdigit():
            raise GwError(400, "bad_query", "day must be YYYY-MM-DD")
        return JSONResponse({"clips": await asyncio.get_running_loop().run_in_executor(None, self.cameras.clips, day, cid)})

    @staticmethod
    def _moment(request):
        t = request.query_params.get("time", "").replace("T", " ")[:19]
        import re as _re
        if not _re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$", t):
            raise GwError(400, "bad_query", "time must be YYYY-MM-DD HH:MM:SS")
        return t

    async def cam_archive_at(self, request):
        self._cam(request)
        t = self._moment(request)
        loop = asyncio.get_running_loop()
        lenses = await loop.run_in_executor(None, self.cameras.at, t)
        st = await loop.run_in_executor(None, self.cameras.status)
        return JSONResponse({"time": t, "lenses": lenses, "status": st})

    async def cam_archive_step(self, request):
        self._cam(request)
        t = self._moment(request)
        d = request.query_params.get("dir", "")
        return JSONResponse({"time": await asyncio.get_running_loop().run_in_executor(None, self.cameras.step, t, d)})

    async def cam_clip_video(self, request):
        p = self._cam(request)
        path, row = self.cameras.clip_file(request.path_params["cid"])
        if "range" not in request.headers or request.headers["range"].replace(" ", "").startswith("bytes=0-"):
            self._caudit(p, "camera_clip_play", str(row["id"]), {"camera": "cam%d" % row["ch"], "begin": row["begin"]})
        return FileResponse(path, media_type="video/mp4")


def build(app_obj, extra_routes=(), lifespan=None):
    a = app_obj
    routes = [
        Route("/v1/health", a.health, methods=["GET"]),
        Route("/v1/auth/login", a.login, methods=["POST"]),
        Route("/v1/auth/logout", a.logout, methods=["POST"]),
        Route("/v1/auth/session", a.session, methods=["GET"]),
        Route("/v1/enrol", a.enrol, methods=["POST"]),
        Route("/v1/app/login", a.app_login, methods=["POST"]),
        Route("/v1/app/session", a.app_session, methods=["POST"]),
        Route("/v1/app/logout", a.app_logout, methods=["POST"]),
        Route("/v1/app/update-key", a.update_key, methods=["POST"]),
        Route("/v1/releases", a.releases_list, methods=["GET"]),
        Route("/v1/releases/stop", a.release_stop, methods=["POST"]),
        Route("/v1/releases/resume", a.release_resume, methods=["POST"]),
        Route("/v1/releases/{code:int}/publish", a.release_publish, methods=["POST"]),
        Route("/v1/capabilities", a.capabilities, methods=["GET"]),
        Route("/v1/people", a.people_list, methods=["GET"]),
        Route("/v1/people", a.people_create, methods=["POST"]),
        Route("/v1/people/{id}", a.people_patch, methods=["PATCH"]),
        Route("/v1/people/{id}/enrolment-codes", a.enrol_code_create, methods=["POST"]),
        Route("/v1/people/{id}/setup-link", a.setup_link_create, methods=["POST"]),
        Route("/v1/phones", a.phones_list, methods=["GET"]),
        Route("/v1/phones/{id}", a.phone_revoke, methods=["DELETE"]),
        Route("/v1/devices", a.devices_list, methods=["GET"]),
        Route("/v1/devices/{id}", a.device_get, methods=["GET"]),
        Route("/v1/devices/{id}", a.device_patch, methods=["PATCH"]),
        Route("/v1/devices/{id}/run", a.device_run_start, methods=["POST"]),
        Route("/v1/devices/{id}/run", a.device_run_end, methods=["DELETE"]),
        Route("/v1/devices/{id}/run/extend", a.device_run_extend, methods=["POST"]),
        Route("/v1/devices/{id}/switch", a.device_switch, methods=["POST"]),
        Route("/v1/vacuums", a.vacuums_list, methods=["GET"]),
        Route("/v1/vacuums/{id}/scenarios/{scenario}/start", a.vac_start, methods=["POST"]),
        Route("/v1/vacuums/{id}/pause", a.vac_pause, methods=["POST"]),
        Route("/v1/vacuums/{id}/resume", a.vac_resume, methods=["POST"]),
        Route("/v1/vacuums/{id}/dock", a.vac_dock, methods=["POST"]),
        Route("/v1/schedules/{id}", a.schedule_get, methods=["GET"]),
        Route("/v1/schedules/{id}", a.schedule_put, methods=["PUT"]),
        Route("/v1/schedules/{id}/preview", a.schedule_preview, methods=["POST"]),
        Route("/v1/schedules/{id}/undo", a.schedule_undo, methods=["POST"]),
        Route("/v1/schedules/{id}/exceptions", a.exceptions_list, methods=["GET"]),
        Route("/v1/schedules/{id}/exceptions", a.exception_add, methods=["POST"]),
        Route("/v1/exceptions/{xid}", a.exception_delete, methods=["DELETE"]),
        Route("/v1/cameras", a.cam_list, methods=["GET"]),
        Route("/v1/cameras/archive/days", a.cam_archive_days, methods=["GET"]),
        Route("/v1/cameras/archive/clips", a.cam_archive_clips, methods=["GET"]),
        Route("/v1/cameras/archive/at", a.cam_archive_at, methods=["GET"]),
        Route("/v1/cameras/archive/step", a.cam_archive_step, methods=["GET"]),
        Route("/v1/cameras/archive/clips/{cid:int}/video", a.cam_clip_video, methods=["GET"]),
        Route("/v1/cameras/ptz", a.cam_ptz_status, methods=["GET"]),
        Route("/v1/cameras/ptz/tour", a.cam_ptz_tour, methods=["POST"]),
        Route("/v1/cameras/{id}/snapshot", a.cam_snapshot, methods=["GET"]),
        Route("/v1/cameras/{id}/live", a.cam_live, methods=["GET"]),
        Route("/v1/services", a.services, methods=["GET"]),
        Route("/v1/events", a.events, methods=["GET"]),
        Route("/v1/audit", a.audit, methods=["GET"]),
        Route("/v1/parental/children", a.p_children, methods=["GET"]),
        Route("/v1/parental/children", a.p_child_add, methods=["POST"]),
        Route("/v1/parental/candidates", a.p_candidates, methods=["GET"]),
        Route("/v1/parental/removed-children", a.p_removed_list, methods=["GET"]),
        Route("/v1/parental/removed-children/{rid}/restore", a.p_removed_restore, methods=["POST"]),
        Route("/v1/parental/children/{id}", a.p_child, methods=["GET"]),
        Route("/v1/parental/children/{id}", a.p_child_patch, methods=["PATCH"]),
        Route("/v1/parental/children/{id}", a.p_child_remove, methods=["DELETE"]),
        Route("/v1/parental/children/{id}/setup-checklist", a.p_checklist, methods=["GET"]),
        Route("/v1/parental/children/{id}/windows", a.p_windows_get, methods=["GET"]),
        Route("/v1/parental/children/{id}/windows", a.p_windows_put, methods=["PUT"]),
        Route("/v1/parental/children/{id}/windows/preview", a.p_windows_preview, methods=["POST"]),
        Route("/v1/parental/children/{id}/windows/undo", a.p_windows_undo, methods=["POST"]),
        Route("/v1/parental/children/{id}/exceptions", a.p_exceptions_list, methods=["GET"]),
        Route("/v1/parental/children/{id}/exceptions", a.p_exception_grant, methods=["POST"]),
        Route("/v1/parental/children/{id}/exceptions/{xid}", a.p_exception_cancel, methods=["DELETE"]),
        Route("/v1/parental/children/{id}/activity", a.p_activity, methods=["GET"]),
        Route("/v1/parental/children/{id}/domains", a.p_domains_get, methods=["GET"]),
        Route("/v1/parental/children/{id}/domains", a.p_domain_add, methods=["POST"]),
        Route("/v1/parental/children/{id}/domains", a.p_domain_remove, methods=["DELETE"]),
        Route("/v1/parental/children/{id}/domains/undo", a.p_domain_undo, methods=["POST"]),
        Route("/v1/parental/health", a.p_health, methods=["GET"]),
        Route("/v1/parental/filter-lists", a.fl_list, methods=["GET"]),
        Route("/v1/parental/filter-lists", a.fl_add, methods=["POST"]),
        Route("/v1/parental/filter-lists/catalogue", a.fl_catalogue, methods=["GET"]),
        Route("/v1/parental/filter-lists/{id}", a.fl_patch, methods=["PATCH"]),
        Route("/v1/parental/filter-lists/{id}", a.fl_remove, methods=["DELETE"]),
        Route("/v1/parental/filter-lists/{id}/refresh", a.fl_refresh, methods=["POST"]),
        Route("/v1/parental/filter-lists/{id}/revert", a.fl_revert, methods=["POST"]),
    ] + list(extra_routes)

    async def gw_error(request, exc):
        return err_response(exc)

    async def not_found(request, exc):
        if request.url.path.startswith("/v1/"):
            return err_response(GwError(404, "not_found", "no such endpoint"))
        return Response("not found", status_code=404, media_type="text/plain")

    async def method_not_allowed(request, exc):
        return err_response(GwError(405, "method_not_allowed", "method not allowed"))

    async def server_error(request, exc):
        return err_response(GwError(500, "internal_error", "internal error"))        # no detail: an exception text could contain a secret

    class NoStore:
        """Task 30: no API answer is ever cacheable (a stale "OFF" on a heater switch is worse than an error). Adds the header where a handler did not set one."""
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http" or not scope["path"].startswith("/v1/"):
                return await self.app(scope, receive, send)

            async def send2(message):
                if message["type"] == "http.response.start":
                    hs = list(message.get("headers") or [])
                    if not any(k.lower() == b"cache-control" for k, _v in hs):
                        hs.append((b"cache-control", b"no-store"))
                    message = dict(message, headers=hs)
                await send(message)
            return await self.app(scope, receive, send2)

    app = Starlette(routes=routes, lifespan=lifespan, middleware=[Middleware(door.DoorMiddleware), Middleware(NoStore)], exception_handlers={GwError: gw_error, 404: not_found, 405: method_not_allowed, Exception: server_error})
    app.state.core = a
    return app
