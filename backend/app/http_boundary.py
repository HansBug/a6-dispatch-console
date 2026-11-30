from fastapi.responses import JSONResponse


def failure(status, code, message):
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


class HTTPBoundary:
    """Validate the actual browser authority and cap request bodies before JSON decoding."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {}
        for key, value in scope["headers"]:
            headers.setdefault(key, []).append(value.decode("latin1"))

        async def secured(event):
            if event["type"] == "http.response.start":
                event.setdefault("headers", []).extend(
                    [
                        (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (b"x-frame-options", b"DENY"),
                        (
                            b"content-security-policy",
                            b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
                        ),
                    ]
                )
            await send(event)

        async def reject(status, code, message):
            await failure(status, code, message)(scope, receive, secured)

        hosts = headers.get(b"host", [])
        own = scope["scheme"] + "://" + hosts[0].lower() if len(hosts) == 1 else ""
        if own not in scope["app"].state.runtime.origins:
            return await reject(403, "untrusted_host", "This workspace origin is not configured.")
        mutation = scope["method"] in {"POST", "PUT", "PATCH", "DELETE"}
        if mutation:
            if headers.get(b"origin") != [own] or headers.get(b"sec-fetch-site", ["same-origin"])[0] not in (
                "same-origin",
                "none",
            ):
                return await reject(403, "origin_failed", "Use the workspace's own browser origin.")
            size = headers.get(b"content-length", [])
            if size and (len(size) != 1 or not size[0].isdigit() or len(size[0]) > 6 or int(size[0]) > 16384):
                return await reject(413, "body_too_large", "The request exceeds its size limit.")
            data = bytearray()
            while True:
                event = await receive()
                if event["type"] == "http.disconnect":
                    return
                data.extend(event.get("body", b""))
                if len(data) > 16384:
                    return await reject(413, "body_too_large", "The request exceeds its size limit.")
                if not event.get("more_body"):
                    break
            types = headers.get(b"content-type", [])
            if data and (len(types) != 1 or types[0].partition(";")[0].strip().lower() != "application/json"):
                return await reject(415, "content_type", "Send a JSON request body.")
            sent = False
            original_receive = receive

            async def replay():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": bytes(data), "more_body": False}
                return await original_receive()

            receive = replay
        return await self.app(scope, receive, secured)
