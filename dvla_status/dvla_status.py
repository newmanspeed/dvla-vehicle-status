#!/usr/bin/env python3
"""DVLA Vehicle Status - Home Assistant add-on.

Polls the official DVLA Vehicle Enquiry Service (VES) API for every
vehicle listed in the add-on options and publishes one sensor per
vehicle into Home Assistant, plus a master sensor.dvla_garage whose
'vehicles' attribute lists them all. The dashboard card loops over
that attribute, so adding or removing a car only means editing the
add-on's vehicle list - no dashboard or YAML changes needed.

Stdlib only: no pip dependencies.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

OPTIONS_PATH = "/data/options.json"
PREV_ENTITIES_PATH = "/data/prev_entities.json"
NOTES_PATH = "/data/notes.json"
PHOTOS_DIR = "/data/photos"
DVLA_URL = "https://driver-vehicle-licensing.api.gov.uk/vehicle-enquiry/v1/vehicles"
PORT = 5001
# HA core on HAOS is normally reachable on the hassio network as
# 'homeassistant'; the .2/.1 addresses are fallbacks. An explicit
# ha_url option (tried first) overrides all of these.
HA_CANDIDATES = ["http://homeassistant:8123", "http://172.30.32.2:8123", "http://172.30.32.1:8123"]
MASTER_ENTITY = "sensor.dvla_garage"

_lock = Lock()
_cache = {"vehicles": [], "last_refresh": None, "ha_base": None, "errors": {}}


def log(msg):
    print("[dvla] %s" % msg, flush=True)


def load_options():
    try:
        with open(OPTIONS_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:  # missing/invalid options file
        log("could not read %s: %s" % (OPTIONS_PATH, exc))
        return {}


def parse_vehicles(text):
    """Entries like 'Owner, AB12CDE' or 'Owner, AB12CDE, BMW M3'.

    Separated by newlines or semicolons - the HA options form is a
    single-line box, so pasted multi-line lists lose their newlines.
    """
    out = []
    for line in re.split(r"[\n;]+", text or ""):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2 or not parts[1]:
            continue
        owner = parts[0] or "Vehicle"
        reg = parts[1].replace(" ", "").upper()
        name = parts[2] if len(parts) > 2 else ""
        out.append({"owner": owner, "reg": reg, "name": name})
    return out


def parse_car_images(text):
    """Entries like 'REG, https://.../photo.jpg' separated by ; or newlines."""
    out = {}
    for line in re.split(r"[\n;]+", text or ""):
        line = line.strip()
        if not line or line.startswith("#") or "," not in line:
            continue
        reg, url = [p.strip() for p in line.split(",", 1)]
        if reg and url:
            out[reg.upper()] = url
    return out


def _local_photo(reg):
    """Path of a photo uploaded via the notes page, or None."""
    reg = reg.lower()
    try:
        for name in os.listdir(PHOTOS_DIR):
            if name.lower().startswith(reg + "."):
                return os.path.join(PHOTOS_DIR, name)
    except OSError:
        pass
    return None


def _image_ext(data):
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def save_uploaded_photo(reg, content_type, body):
    """Store an uploaded photo for a vehicle. Returns (path, error)."""
    from email import policy
    from email.parser import BytesParser
    if len(body) > 12 * 1024 * 1024:
        return None, "image too large (max 10 MB)"
    header = ("Content-Type: %s\r\nMIME-Version: 1.0\r\n\r\n" % content_type).encode()
    try:
        msg = BytesParser(policy=policy.default).parsebytes(header + body)
    except Exception as exc:
        return None, "could not parse upload: %s" % exc
    for part in msg.iter_parts():
        if part.get_content_maintype() == "multipart":
            continue
        data = part.get_payload(decode=True)
        if not data:
            continue
        ext = _image_ext(data)
        if not ext:
            return None, "not a recognised image (JPEG, PNG, GIF or WebP)"
        if len(data) > 10 * 1024 * 1024:
            return None, "image too large (max 10 MB)"
        old = _local_photo(reg)
        if old:
            try:
                os.remove(old)
            except OSError:
                pass
        os.makedirs(PHOTOS_DIR, exist_ok=True)
        path = os.path.join(PHOTOS_DIR, "%s.%s" % (reg.lower(), ext))
        with open(path, "wb") as fh:
            fh.write(data)
        return path, None
    return None, "no image found in the upload"


def load_notes():
    try:
        with open(NOTES_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def apply_note(reg, text):
    """Save a note for a vehicle and re-publish its sensor immediately."""
    reg = reg.upper()
    notes = load_notes()
    notes[reg.lower()] = text
    try:
        with open(NOTES_PATH, "w", encoding="utf-8") as fh:
            json.dump(notes, fh)
    except Exception as exc:
        log("could not save notes file: %s" % exc)
    options = load_options()
    token = options.get("ha_token", "")
    base = _cache.get("ha_base")
    with _lock:
        metas = _cache["vehicles"]
    found = False
    for m in metas:
        if m["registration"].upper() == reg:
            found = True
            if text:
                m["attributes"]["notes"] = text
            else:
                m["attributes"].pop("notes", None)
            if base and token:
                try:
                    ha_request(base, token, "POST", "/api/states/%s" % m["entity"],
                               {"state": m["state"], "attributes": m["attributes"]})
                except Exception as exc:
                    log("could not re-publish %s after note save: %s" % (m["entity"], exc))
    log("note saved for %s" % reg)
    return found


def status_of(mot_days, tax_status, warn_days):
    """Green / yellow / red tile colouring plus a list of issues."""
    issues = []
    if mot_days is not None:
        if mot_days < 0:
            issues.append("MOT expired")
        elif mot_days <= warn_days:
            issues.append("MOT due in %d days" % mot_days)
    if tax_status == "Not taxed":
        issues.append("Not taxed")
    color = "red" if "MOT expired" in issues else ("yellow" if issues else "green")
    return color, issues


def entity_id_for(v):
    slug = "".join(c if c.isalnum() else "_" for c in v["reg"].lower()).strip("_")
    return "sensor.dvla_%s" % slug


def dvla_lookup(reg, api_key):
    req = urllib.request.Request(
        DVLA_URL,
        data=json.dumps({"registrationNumber": reg}).encode(),
        headers={"x-api-key": api_key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode()), None
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode(errors="replace")[:200]
        except Exception:
            detail = ""
        return None, "HTTP %s: %s" % (exc.code, detail)
    except Exception as exc:
        return None, str(exc)


def days_until(datestr):
    try:
        return (datetime.strptime(datestr, "%Y-%m-%d").date() - date.today()).days
    except Exception:
        return None


def build_sensor(v, data, error, image_url="", notes="", warn_days=30):
    ent = entity_id_for(v)
    if data is None:
        attrs = {
            "friendly_name": v["name"] or v["reg"],
            "owner": v["owner"],
            "registration": v["reg"],
            "error": error or "lookup failed",
            "status_color": "yellow",
            "issues": "lookup failed",
        }
        if image_url:
            attrs["image_url"] = image_url
        if notes:
            attrs["notes"] = notes
        return ent, {"state": "Unavailable", "attributes": attrs}
    mot_expiry = data.get("motExpiryDate")
    mot_days = days_until(mot_expiry)
    if mot_days is None:
        mot_state = data.get("motStatus") or "No MOT data"
    elif mot_days < 0:
        mot_state = "MOT EXPIRED"
    elif mot_days <= 30:
        mot_state = "MOT due in %d days" % mot_days
    else:
        mot_state = "MOT valid, %d days left" % mot_days
    make = (data.get("make") or "").title()
    friendly = v["name"] or ("%s %s" % (make, v["reg"]) if make else v["reg"])
    attrs = {
        "friendly_name": friendly,
        "owner": v["owner"],
        "registration": v["reg"],
        "make": make,
        "colour": data.get("colour"),
        "fuel_type": (data.get("fuelType") or "").title() or None,
        "engine_capacity": data.get("engineCapacity"),
        "co2_emissions": data.get("co2Emissions"),
        "year_of_manufacture": data.get("yearOfManufacture"),
        "first_registration": data.get("monthOfFirstRegistration"),
        "mot_status": data.get("motStatus"),
        "mot_expiry_date": mot_expiry,
        "mot_days_left": mot_days,
        "tax_status": data.get("taxStatus"),
        "tax_due_date": data.get("taxDueDate"),
    }
    color, issues = status_of(mot_days, data.get("taxStatus"), warn_days)
    attrs["status_color"] = color
    if issues:
        attrs["issues"] = ", ".join(issues)
    if image_url:
        attrs["image_url"] = image_url
    if notes:
        attrs["notes"] = notes
    attrs = {k: val for k, val in attrs.items() if val is not None}
    return ent, {"state": mot_state[:255], "attributes": attrs}


def ha_request(base, token, method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        base + path,
        data=data,
        headers={"Authorization": "Bearer %s" % token, "Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status


def detect_ha(options):
    candidates = []
    if options.get("ha_url"):
        candidates.append(options["ha_url"].rstrip("/"))
    candidates += [c for c in HA_CANDIDATES if c not in candidates]
    token = options.get("ha_token", "")
    for base in candidates:
        try:
            ha_request(base, token, "GET", "/api/")
            log("Home Assistant reachable at %s" % base)
            return base
        except Exception as exc:
            log("  %s not usable: %s" % (base, exc))
    return None


TILE_COLORS = {
    "green": ("#2e7d32", "#e8f5e9", "\U0001F7E2"),
    "yellow": ("#f9a825", "#fff8e1", "\U0001F7E1"),
    "red": ("#c62828", "#fdecea", "\U0001F534"),
}

TILES_CSS = """
body{font-family:sans-serif;margin:12px;background:#f4f4f4;color:#1a1a1a}
@media (prefers-color-scheme: dark){body{background:#111;color:#eee}
 a.tile{box-shadow:0 1px 6px rgba(0,0,0,.6)}}
h1{font-size:18px;margin:0 0 2px}
.meta{font-size:12px;opacity:.6;margin-bottom:10px}
.meta a{color:#03a9f4}
.grid{display:flex;flex-wrap:wrap;gap:10px}
a.tile{display:block;width:196px;border:3px solid;border-radius:12px;
 padding:8px;text-decoration:none;color:#1a1a1a;
 box-shadow:0 1px 4px rgba(0,0,0,.15)}
a.tile:hover{filter:brightness(.97)}
a.tile img{width:100%;height:96px;object-fit:cover;border-radius:6px;
 display:block}
.ph{height:96px;border-radius:6px;background:rgba(0,0,0,.06);
 display:flex;align-items:center;justify-content:center;font-size:44px}
.name{font-weight:700;font-size:14px;margin-top:6px}
.sub{opacity:.65;font-size:11px}
.stat{font-size:12px;margin-top:4px}
.tax{font-size:11px;opacity:.8;margin-top:2px}
.note{font-size:11px;margin-top:4px;font-style:italic}
.hint{font-size:10px;margin-top:6px;opacity:.55}
.wait{padding:40px;text-align:center;opacity:.7}
"""


def tiles_page(snapshot):
    """The full garage page the dashboard iframe embeds."""
    from html import escape as esc
    rows = []
    for m in snapshot["vehicles"]:
        a = m["attributes"]
        border, tint, dot = TILE_COLORS.get(a.get("status_color", "green"),
                                            TILE_COLORS["green"])
        reg = esc(a.get("registration", ""))
        if a.get("image_url") or _local_photo(a.get("registration", "")):
            img = ('<img src="/photo/%s" alt="%s" '
                   'onerror="this.style.display=\'none\'">'
                   % (reg, esc(a.get("friendly_name", ""), quote=True)))
        else:
            img = '<div class="ph">\U0001F697</div>'
        tax = ""
        if a.get("tax_status"):
            due = " · until %s" % a["tax_due_date"] if a.get("tax_due_date") else ""
            tax = '<div class="tax">Tax: %s%s</div>' % (esc(a["tax_status"]), due)
        note = ""
        if a.get("notes"):
            text = a["notes"]
            if len(text) > 90:
                text = text[:90] + "…"
            note = '<div class="note">\U0001F4DD %s</div>' % esc(text)
        rows.append(
            '<a class="tile" href="/notes/%s" '
            'style="border-color:%s;background:%s">%s'
            '<div class="name">%s</div>'
            '<div class="sub">%s · %s</div>'
            '<div class="stat">%s %s</div>%s%s'
            '<div class="hint">tap to add / edit notes</div></a>' % (
                reg, border, tint, img,
                esc(a.get("friendly_name", "")),
                esc(a.get("registration", "")), esc(a.get("owner", "")),
                dot, esc(m["state"]), tax, note))
    if rows:
        body = '<div class="grid">%s</div>' % "".join(rows)
    else:
        body = ('<div class="wait">No vehicles yet - the add-on has not '
                'completed its first refresh.</div>')
    return (
        "<html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width'>"
        "<meta http-equiv='refresh' content='300'>"
        "<title>DVLA Garage</title><style>%s</style></head><body>"
        "<h1>\U0001F697 DVLA Garage</h1>"
        "<div class='meta'>Last refresh: %s · <a href='/'>table view</a>"
        "</div>%s</body></html>"
        % (TILES_CSS, snapshot.get("last_refresh") or "never", body))


def publish(base, token, entity_states, vehicles_meta, errors, addon_url=""):
    with _lock:
        _cache["vehicles"] = vehicles_meta
        _cache["errors"] = errors
        _cache["last_refresh"] = datetime.now().isoformat(timespec="seconds")
        _cache["ha_base"] = base
    entity_ids = []
    for ent, payload in entity_states:
        try:
            ha_request(base, token, "POST", "/api/states/%s" % ent, payload)
            entity_ids.append(ent)
        except Exception as exc:
            log("failed to push %s: %s" % (ent, exc))
    if entity_ids:
        ha_request(base, token, "POST", "/api/states/%s" % MASTER_ENTITY, {
            "state": str(len(entity_ids)),
            "attributes": {
                "friendly_name": "DVLA garage",
                "vehicles": entity_ids,
                "last_refresh": _cache["last_refresh"],
                "addon_url": addon_url,
            },
        })
    # Retire sensors for vehicles that were removed from the list.
    try:
        with open(PREV_ENTITIES_PATH, encoding="utf-8") as fh:
            prev = set(json.load(fh))
    except Exception:
        prev = set()
    stale = prev - set(entity_ids)
    for ent in stale:
        try:
            ha_request(base, token, "POST", "/api/states/%s" % ent,
                       {"state": "removed", "attributes": {"friendly_name": ent}})
            log("marked removed vehicle sensor as retired: %s" % ent)
        except Exception:
            pass
    with open(PREV_ENTITIES_PATH, "w", encoding="utf-8") as fh:
        json.dump(sorted(entity_ids), fh)
    log("published %d vehicle sensors to %s" % (len(entity_ids), base))


def refresh_once(options):
    api_key = options.get("dvla_api_key", "")
    if not api_key:
        log("no dvla_api_key set - add it in the add-on Configuration tab")
        return
    vehicles = parse_vehicles(options.get("vehicles", ""))
    if not vehicles:
        log("no vehicles listed in options")
        return
    base = _cache.get("ha_base") or detect_ha(options)
    if not base:
        log("could not reach Home Assistant - set ha_url if auto-detection fails")
        return
    token = options.get("ha_token", "")
    images = parse_car_images(options.get("car_images", ""))
    notes = load_notes()
    warn_days = int(options.get("mot_warn_days") or 30)
    addon_url = (options.get("addon_url") or "").rstrip("/")
    states, meta, errors = [], [], {}
    for v in vehicles:
        data, err = dvla_lookup(v["reg"], api_key)
        ent, payload = build_sensor(v, data, err, images.get(v["reg"], ""),
                                    notes.get(v["reg"].lower(), ""), warn_days)
        states.append((ent, payload))
        meta.append({"entity": ent, "owner": v["owner"], "registration": v["reg"],
                     "state": payload["state"], "attributes": payload["attributes"]})
        if err:
            errors[v["reg"]] = err
            log("%s: %s" % (v["reg"], err))
        time.sleep(1.5)  # DVLA rate limit is 2 requests/second
    publish(base, token, states, meta, errors, addon_url)


PAGE_STYLE = (
    "body{font-family:sans-serif;background:#f4f4f4;color:#222;max-width:640px;"
    "margin:24px auto;padding:0 16px}"
    "textarea{width:100%;box-sizing:border-box;min-height:160px;font-size:15px;"
    "padding:10px;border-radius:8px;border:1px solid #bbb}"
    "button{margin-top:10px;padding:10px 22px;font-size:15px;border:0;"
    "border-radius:8px;background:#03a9f4;color:#fff;cursor:pointer}"
    "a{color:#03a9f4}"
)


def notes_page(reg, snapshot):
    name, owner = reg, ""
    for v in snapshot["vehicles"]:
        if v["registration"].upper() == reg:
            name = v["attributes"].get("friendly_name", reg)
            owner = v["attributes"].get("owner", "")
            break
    text = load_notes().get(reg.lower(), "")
    import html as _html
    has_photo = bool(_local_photo(reg))
    photo_html = (
        "<div style='margin:16px 0'>"
        "<img src='/photo/%s' style='max-width:100%%;max-height:200px;"
        "border-radius:8px;display:block' "
        "onerror=\"this.style.display='none'\">"
        "<form method='post' action='/notes/%s/photo' "
        "enctype='multipart/form-data' style='margin-top:8px'>"
        "<input type='file' name='photo' accept='image/*'>"
        "<br><button type='submit'>%s</button></form>%s</div>"
        % (reg, reg, "Replace photo" if has_photo else "Upload photo",
           ("<form method='post' action='/notes/%s/photo/delete' "
            "style='margin-top:6px'><button type='submit'>Remove photo</button>"
            "</form>" % reg) if has_photo else "")
    )
    return (
        "<html><head><meta name='viewport' content='width=device-width'>"
        "<title>Notes - %s</title><style>%s</style></head><body>"
        "<p><a href='/tiles'>&larr; back to garage</a></p>"
        "<h2>%s <small>(%s)</small></h2>"
        "%s"
        "<form method='post' action='/notes/%s'>"
        "<textarea name='notes' placeholder='Service due, insurance renewal, "
        "tyre pressures, anything...'>%s</textarea>"
        "<br><button type='submit'>Save note</button>"
        "</form></body></html>"
    ) % (_html.escape(name), PAGE_STYLE, _html.escape(name), _html.escape(owner),
         photo_html, reg, _html.escape(text))


def back_page(reg, msg):
    return (
        "<html><head><meta name='viewport' content='width=device-width'>"
        "<title>Done</title><style>%s</style></head><body>"
        "<h2>%s</h2><p><a href='/notes/%s'>Back to notes &amp; photo</a> "
        "&middot; <a href='/tiles'>Back to garage</a></p></body></html>"
    ) % (PAGE_STYLE, msg, reg)


def saved_page(reg, ok):
    msg = ("Note saved. It will show on the dashboard tile after the page "
           "reloads (within a few seconds)." if ok else
           "Vehicle not recognised - it may have been removed from the list.")
    return (
        "<html><head><meta name='viewport' content='width=device-width'>"
        "<title>Saved</title><style>%s</style></head><body>"
        "<h2>%s</h2><p><a href='/notes/%s'>Edit again</a> &middot; "
        "<a href='/tiles'>Back to garage</a></p></body></html>"
    ) % (PAGE_STYLE, msg, reg)


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype="application/json", code=200):
        raw = body.encode() if isinstance(body, str) else json.dumps(body, indent=1).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        with _lock:
            snapshot = json.loads(json.dumps(_cache))
        if self.path.startswith("/api/vehicles"):
            self._send(snapshot)
        elif self.path == "/tiles" or self.path.startswith("/tiles?"):
            self._send(tiles_page(snapshot), ctype="text/html")
        elif self.path.startswith("/photo/"):
            self._serve_photo(self.path[len("/photo/"):].strip("/").upper())
        elif self.path.startswith("/notes/"):
            reg = self.path[len("/notes/"):].strip("/").upper()
            self._send(notes_page(reg, snapshot), ctype="text/html")
        elif self.path == "/" or self.path.startswith("/index"):
            rows = []
            for v in snapshot["vehicles"]:
                a = v["attributes"]
                note = a.get("notes", "")
                note_link = ("<a href='/notes/%s'>%s</a>" % (
                    v["registration"],
                    (note[:40] + ("..." if len(note) > 40 else "")) or "add note"))
                rows.append(
                    "<tr><td>%s</td><td><b>%s</b><br><small>%s</small></td><td>%s</td>"
                    "<td>%s</td><td>%s</td><td>%s</td></tr>" % (
                        a.get("owner", ""), a.get("friendly_name", ""), v["registration"],
                        v["state"], a.get("mot_expiry_date", "-"), a.get("tax_status", "-"),
                        note_link))
            self._send(
                "<html><head><title>DVLA Vehicle Status</title></head><body "
                "style='font-family:sans-serif'><h2>DVLA Vehicle Status</h2>"
                "<p>Last refresh: %s &middot; HA: %s</p>"
                "<table border='1' cellpadding='6' style='border-collapse:collapse'>"
                "<tr><th>Owner</th><th>Vehicle</th><th>Status</th><th>MOT expiry</th>"
                "<th>Tax</th><th>Notes</th></tr>%s</table>"
                "<p><a href='/api/vehicles'>raw JSON</a></p></body></html>" % (
                    snapshot["last_refresh"], snapshot["ha_base"], "".join(rows)),
                ctype="text/html")
        else:
            self._send({"error": "not found"}, code=404)

    def _serve_photo(self, reg):
        """Serve a car photo: uploaded photo first, then the car_images
        option (302 for external URLs, proxy for /local/... paths which
        only resolve on the HA origin)."""
        local = _local_photo(reg)
        if local:
            import mimetypes
            ctype = mimetypes.guess_type(local)[0] or "application/octet-stream"
            with open(local, "rb") as fh:
                data = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(data)
            return
        images = parse_car_images(load_options().get("car_images", ""))
        url = images.get(reg)
        if not url:
            self._send({"error": "no image configured for %s" % reg}, code=404)
            return
        if url.startswith(("http://", "https://")):
            self.send_response(302)
            self.send_header("Location", url)
            self.end_headers()
            return
        base = _cache.get("ha_base")
        if not base:
            self._send({"error": "Home Assistant not reachable"}, code=502)
            return
        try:
            req = urllib.request.Request(
                base + url,
                headers={"Authorization": "Bearer %s"
                           % load_options().get("ha_token", "")})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
                ctype = resp.headers.get("Content-Type", "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(data)
        except Exception as exc:
            self._send({"error": "could not fetch image: %s" % exc}, code=404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        if self.path.startswith("/notes/") and self.path.endswith("/photo"):
            reg = self.path[len("/notes/"):-len("/photo")].strip("/").upper()
            path, err = save_uploaded_photo(reg, self.headers.get("Content-Type", ""), body)
            log("photo upload %s: %s" % (reg, err or path))
            self._send(back_page(reg, err or "Photo saved for %s." % reg),
                       ctype="text/html", code=200 if not err else 400)
        elif self.path.startswith("/notes/") and self.path.endswith("/photo/delete"):
            reg = self.path[len("/notes/"):-len("/photo/delete")].strip("/").upper()
            old = _local_photo(reg)
            if old:
                try:
                    os.remove(old)
                except OSError:
                    pass
            self._send(back_page(reg, "Photo removed." if old else "No photo to remove."),
                       ctype="text/html")
        elif self.path.startswith("/notes/"):
            reg = self.path[len("/notes/"):].strip("/").upper()
            form = urllib.parse.parse_qs(body.decode(errors="replace"))
            text = (form.get("notes", [""])[0]).strip()[:2000]
            ok = apply_note(reg, text)
            self._send(saved_page(reg, ok), ctype="text/html")
        else:
            self._send({"error": "not found"}, code=404)

    def log_message(self, fmt, *args):  # keep stdout tidy
        pass


def main():
    options = load_options()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log("status page on port %d" % PORT)
    while True:
        options = load_options()  # re-read so option edits apply next cycle
        try:
            refresh_once(options)
        except Exception as exc:
            log("refresh error: %s" % exc)
        hours = int(options.get("refresh_hours") or 6)
        log("next refresh in %d hour(s)" % hours)
        time.sleep(max(1, hours) * 3600)


if __name__ == "__main__":
    main()