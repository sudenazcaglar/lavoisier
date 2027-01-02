#!/usr/bin/env python3
"""Local, in-memory preview of the real catalog UI; never connects to Azure."""
import argparse
import json
import mimetypes
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

WEB = Path(__file__).resolve().parents[1] / "backend" / "app" / "web"


def products(photo):
    definitions = [
        ("NV-001", "NOVA AIR 01 · Wireless earbuds", "Audio", "899",
         "Bluetooth 5.3 connectivity. Touch controls. Charging case.", {"Color": "Black", "Bluetooth": "5.3"}),
        ("NV-002", "NOVA CHARGE 02 · Fast charger", "Accessories", "449",
         "Compact USB-C Power Delivery adapter.", {"Output": "20 W", "Color": "White"}),
        ("NV-003", "NOVA LINK 03 · USB-C cable", "Accessories", "249",
         "Braided USB-C to USB-C charging cable.", {"Length": "1.5 m", "Power": "60 W"}),
    ]
    result = {}
    for index, (sku, title, category, price, description, attributes) in enumerate(definitions):
        pid = str(uuid4())
        pending = {}
        if index == 0:
            pending["field:attributes.0.value"] = {
                "kind": "field", "path": "attributes.0.value", "name": "Battery life",
                "value": "Up to 24 hours", "reason": "value_not_found"
            }
            if photo:
                pending["photo:0"] = {"kind": "photo", "source_id": "sample-photo",
                                      "observation": "Black earbuds with a charging case."}
        result[pid] = {
            "id": pid, "revision": "0000000000000001", "state": "needs_review",
            "title": title, "sku": sku, "category": category, "description": description,
            "price_amount": price, "currency": "TRY", "attributes": attributes,
            "pending": pending, "field_statuses": {}, "can_approve": not pending,
            "cover_source_id": None, "media": [], "variants": [],
            "evidence": [{"field_path": "price_amount", "original_name": "Sample catalog", "page": 1,
                          "excerpt": f"{price} TL", "locator": {}},
                         {"field_path": "sku", "original_name": "Sample catalog", "page": 1,
                          "excerpt": f"Product code: {sku}", "locator": {}}],
        }
    return result


def make_handler(photo_bytes, photo_type, assistant_preview=False):
    catalog = products(photo_bytes)
    rooms, releases = {}, {}

    def room_view(room):
        return {**room, "products": [{"id": pid, "title": catalog[pid]["title"],
                 "sku": catalog[pid]["sku"], "approved": catalog[pid]["state"] == "ready" and catalog[pid]["can_approve"]}
                 for pid in room["product_ids"]]}

    def room_preview(room):
        items = [catalog[pid] for pid in room["product_ids"]]
        if not items or any(p["state"] != "ready" or not p["can_approve"] for p in items):
            return None
        return {"title": room["title"], "description": room["description"], "revision": room["revision"],
                "product_revisions": {p["id"]: p["revision"] for p in items},
                "products": [{"id": p["id"], **{key: deepcopy(p[key]) for key in ("title","sku","category","description","price_amount","currency","attributes","variants")},
                              "photos": ["/api/photos/sample-photo" for media in p["media"]]} for p in items]}
    signed_in = True

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, data, kind="application/json"):
            if kind == "application/json":
                data = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(data)

        def error(self, status, detail):
            self.reply(status, {"detail": detail})

        def allowed_host(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self):
            if not self.allowed_host():
                return self.error(403, "Use the local preview address.")
            path = urlsplit(self.path).path
            if path in ("/", "/assets/app.css", "/assets/app.js"):
                name = {"/": "index.html", "/assets/app.css": "app.css", "/assets/app.js": "app.js"}[path]
                kind = {"/": "text/html; charset=utf-8", "/assets/app.css": "text/css; charset=utf-8",
                        "/assets/app.js": "text/javascript; charset=utf-8"}[path]
                data = (WEB / name).read_bytes()
                if path == "/":
                    data = data.replace(b"<title>Lavoisier</title>", b"<title>Lavoisier - Local preview</title>")
                return self.reply(200, data, kind)
            if not signed_in:
                return self.error(401, "Use the preview access code: preview")
            if path == "/api/access/session":
                return self.reply(200, {"kind": "owner", "workspace_id": "local-preview", "ingestion_enabled": False, "showrooms_enabled": True,
                                        "assistant_enabled": assistant_preview, "assistant_preview": assistant_preview})
            if path == "/api/products":
                return self.reply(200, list(catalog.values()))
            if path == "/api/showrooms":
                return self.reply(200, [{**r, "product_count": len(r["product_ids"])} for r in rooms.values()])
            parts = path.split("/")
            if len(parts) >= 4 and parts[1:3] == ["api", "showrooms"] and parts[3] in rooms:
                room = rooms[parts[3]]
                if len(parts) == 4:
                    return self.reply(200, room_view(room))
                if parts[4:] == ["preview"]:
                    view = room_preview(room)
                    return self.reply(200, view) if view else self.error(409, "Add approved products before previewing.")
                if parts[4:] == ["release"] and room["release_id"] in releases:
                    return self.reply(200, releases[room["release_id"]])
            if path == "/api/photos":
                return self.reply(200, [{"source_id": "sample-photo", "original_name": "Local sample photo"}] if photo_bytes else [])
            if path == "/api/photos/sample-photo" and photo_bytes:
                return self.reply(200, photo_bytes, photo_type)
            parts = path.split("/")
            if len(parts) == 4 and parts[1:3] == ["api", "products"] and parts[3] in catalog:
                return self.reply(200, catalog[parts[3]])
            self.error(404, "Not available in the local preview.")

        def mutate(self):
            nonlocal signed_in
            if not self.allowed_host() or self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_port}":
                return self.error(403, "Use the local preview address.")
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 <= size <= 256 * 1024:
                    return self.error(413, "Request too large.")
                body = json.loads(self.rfile.read(size)) if size else {}
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, UnicodeError):
                return self.error(400, "Invalid request.")
            path = urlsplit(self.path).path
            if self.command == "POST" and path in ("/api/access/owner", "/api/access/invite"):
                if body.get("token") != "preview":
                    return self.error(401, "Use the preview access code: preview")
                signed_in = True
                return self.reply(200, {"ok": True})
            if not signed_in:
                return self.error(401, "Use the preview access code: preview")
            if self.command == "POST" and path == "/api/access/logout":
                signed_in = False
                return self.reply(200, {"ok": True})
            if self.command == "POST" and path == "/api/products/approve":
                outcomes = {}
                for pid, revision in body.get("selections", {}).items():
                    item = catalog.get(pid)
                    if item and item["revision"] == revision and item["can_approve"]:
                        item["state"] = "ready"
                        outcomes[pid] = "approved"
                    else:
                        outcomes[pid] = "not_approved"
                return self.reply(200, outcomes)

            if self.command == "POST" and path == "/api/showrooms":
                title = body.get("title", "").strip()
                if not title or len(rooms) >= 10:
                    return self.error(409, "Enter a name; up to ten showrooms are allowed.")
                rid = str(uuid4())
                rooms[rid] = {"id": rid, "title": title, "description": body.get("description"),
                              "revision": "0000000000000001", "release_id": None, "product_ids": []}
                return self.reply(201, room_view(rooms[rid]))
            parts = path.split("/")
            if len(parts) >= 4 and parts[1:3] == ["api", "showrooms"] and parts[3] in rooms:
                room = rooms[parts[3]]
                # Explicit opt-in UI exercise only. Never interpret arbitrary
                # language as AI or use a provider. Resolve examples from this
                # local saved release (not fixed product IDs).
                if self.command == "POST" and parts[4:] == ["assistant"] and assistant_preview:
                    release = releases.get(room["release_id"])
                    if not release or body.get("release_id") != release["release_id"]:
                        return self.error(409, "Open the current saved release.")
                    items = release["products"]
                    question = body.get("question")
                    modes = {"Show the collection": ("show_products",items[:10]),
                             "Compare two products": ("compare_products",items[:2]),
                             "Show product details": ("show_product",items[:1]),
                             "Prepare a request": ("prepare_request",items[:2])}
                    if not isinstance(question,str) or question not in modes:
                        return self.error(422, "Choose one of the local preview examples. No live AI is connected.")
                    mode, selected = modes[question]
                    if mode == "compare_products" and len(selected) < 2:
                        return self.error(409, "Add two approved products to compare.")
                    facts = [{"item_id":p["id"],"label":k,"value":v,"path":"attribute","variant":None}
                             for p in selected for k,v in list(p["attributes"].items())[:2]]
                    return self.reply(200,{"release_id":release["release_id"],"language":"en","action":mode,
                        "message":"Local interaction example.","message_code":"preview",
                        "product_ids":[p["id"] for p in selected],"facts":facts,
                        "request_items":[{"item_id":p["id"],"quantity":2} for p in selected] if mode=="prepare_request" else [],
                        "matched_count":len(selected),"coverage":"selected_candidates","catalog_details_complete":True})
                if body.get("revision") != room["revision"]:
                    return self.error(409, "Reload the showroom before editing.")
                if self.command == "PUT" and len(parts) == 4:
                    ids = body.get("product_ids", [])
                    if not body.get("title") or len(ids) > 100 or len(set(ids)) != len(ids) or any(
                        pid not in catalog or catalog[pid]["state"] != "ready" or not catalog[pid]["can_approve"] for pid in ids):
                        return self.error(409, "Choose approved products and enter a showroom name.")
                    room.update(title=body["title"], description=body.get("description"), product_ids=ids,
                                revision=f"{int(room['revision'], 16) + 1:016x}")
                    return self.reply(200, room_view(room))
                if self.command == "POST" and parts[4:] == ["release"]:
                    view = room_preview(room)
                    if view is None or body.get("product_revisions") != view["product_revisions"]:
                        return self.error(409, "Open a fresh preview before saving a release.")
                    release = str(uuid4())
                    releases[release] = {**deepcopy(view), "release_id": release}
                    room.update(release_id=release, revision=f"{int(room['revision'],16)+1:016x}")
                    return self.reply(201, {"release_id": release})
                return self.error(404, "Not available in the local preview.")
            if len(parts) not in (4, 5) or parts[1:3] != ["api", "products"] or parts[3] not in catalog:
                return self.error(404, "Not available in the local preview.")
            item = catalog[parts[3]]
            if item["revision"] != body.get("revision"):
                return self.error(409, "Reload this product before editing.")
            draft = deepcopy(item)
            if self.command == "PATCH" and len(parts) == 4:
                fields = body.get("fields", {})
                if not fields.get("title"):
                    return self.error(400, "A product name is required.")
                for key in ("title", "sku", "category", "description", "price_amount", "currency"):
                    if key in fields:
                        draft[key] = fields[key]
                draft["attributes"] = body.get("attributes", {})
                for key in body.get("decisions", {}):
                    draft["pending"].pop(key, None)
            elif self.command == "PUT" and parts[4:] == ["photos"]:
                sources = body.get("source_ids", [])
                if any(source != "sample-photo" or not photo_bytes for source in sources):
                    return self.error(400, "Choose an available local photo.")
                draft["media"] = [{"source_id": source} for source in sources]
                draft["cover_source_id"] = sources[0] if sources else None
                for key, task in list(draft["pending"].items()):
                    if task["kind"] == "photo" and (task.get("source_id") in sources or key in body.get("dismiss", [])):
                        del draft["pending"][key]
            elif self.command == "PUT" and parts[4:] == ["variants"]:
                draft["variants"] = [{**variant, "id": variant.get("id") or str(uuid4())}
                                     for variant in body.get("variants", [])]
            else:
                return self.error(404, "Not available in the local preview.")
            draft["state"] = "needs_review"
            draft["can_approve"] = not draft["pending"]
            draft["revision"] = f"{int(item['revision'], 16) + 1:016x}"
            catalog[parts[3]] = draft
            self.reply(200, draft)

        do_POST = do_PATCH = do_PUT = mutate

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--photo", type=Path, help="Optional local JPEG, PNG or WebP sample photo.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--assistant-preview", action="store_true", help="Exercise local assistant UI example actions; no AI.")
    args = parser.parse_args()
    photo_bytes, photo_type = None, None
    if args.photo:
        photo_type = mimetypes.guess_type(args.photo.name)[0]
        if photo_type not in ("image/jpeg", "image/png", "image/webp") or not args.photo.is_file() or args.photo.stat().st_size > 10 * 1024 * 1024:
            parser.error("Choose a local JPEG, PNG or WebP of at most 10 MiB.")
        photo_bytes = args.photo.read_bytes()
    with HTTPServer(("127.0.0.1", args.port), make_handler(photo_bytes, photo_type,args.assistant_preview)) as server:
        print(f"Local UI preview: http://127.0.0.1:{server.server_port}", flush=True)
        print("Sample data only. Changes reset on restart. No Azure access. Press Ctrl+C to stop.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
