"""An in-process cmf-server speaking the v1 API that cmflib 0.2.0 talks to:
auth config, password token, mlmd push/pull, and a catch-all for the other
POSTs a push makes (python-env and the like). Records every Authorization
header so tests can assert what was sent.

Shapes follow upstream server/ (db6fb75, auth from #412) and cmflib's own
test stub: replies are wrapped in the {"status", "code", "data", "message"}
envelope, errors carry {"status": "error", "message": ...}, a push that needs
a version update is a 422 with message "version_update", and pulling an
unknown pipeline is a 404. Pull drops the pipeline-level custom properties,
as the real server's merge does.

No device-grant (Keycloak) endpoints: cmflib's device_login only talks to an
https issuer, so a plain-http stub could not serve it; cmfauth's tests mock
server_auth for that path."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _ok(data=None, message="Success"):
    return {"status": "success", "code": 200, "data": data, "message": message}


def _error(code, message):
    return {"status": "error", "code": code, "data": None, "message": message, "errors": []}


class StubCmfServer:
    def __init__(self, mode="required", token="SRV-TOKEN-0001",
                 password=("alice", "pw-secret-0001"), push_status=200):
        self.mode, self.token, self.password = mode, token, password
        self.push_status = push_status   # anything but 200 answers every push with it
        self.pipelines = {}              # server name -> json payload (str), as pushed
        self.auth_seen = []              # Authorization headers received
        self.bodies = []                 # raw request bodies
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj=None, raw=None, headers=()):
                body = raw if raw is not None else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _authed(self):
                h = self.headers.get("Authorization")
                stub.auth_seen.append(h)
                if stub.mode == "off":
                    return True
                if h != f"Bearer {stub.token}":
                    self._send(401, _error(401, "invalid or missing bearer token"),
                               headers=[("WWW-Authenticate", 'Bearer realm="stub"')])
                    return False
                return True

            def do_GET(self):
                if self.path == "/api/v1/auth/config":
                    base = f"http://127.0.0.1:{stub.port}/kc/realms/r"
                    return self._send(200, _ok({
                        "mode": stub.mode, "issuer": base, "realm": "r",
                        "client_id": "d3dsearch",
                        "token_url": base + "/protocol/openid-connect/token",
                        "discovery_url": base + "/.well-known/openid-configuration",
                    }, "Keycloak auth config"))
                self._send(404, _error(404, "Not Found"))

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                stub.bodies.append(body)
                if self.path == "/api/v1/auth/token":
                    # cmflib's password_login sends JSON: grant_type, username,
                    # password, and client_id when the config has one.
                    form = json.loads(body or b"{}")
                    if (form.get("grant_type") == "password"
                            and (form.get("username"), form.get("password")) == stub.password):
                        return self._send(200, _ok({"access_token": stub.token,
                                                    "token_type": "Bearer",
                                                    "expires_in": 300}, "Token issued"))
                    return self._send(401, _error(401, "token request failed: invalid_grant"))
                if not self._authed():
                    return
                if self.path == "/api/v1/mlmd/push":
                    if stub.push_status == 422:
                        return self._send(422, _error(422, "version_update"))
                    if stub.push_status != 200:
                        return self._send(stub.push_status,
                                          _error(stub.push_status, "push failed"))
                    d = json.loads(body)
                    name = d["pipeline_name"]
                    # Compare parsed: two dumps of one store can order keys differently.
                    same = (name in stub.pipelines
                            and json.loads(stub.pipelines[name]) == json.loads(d["json_payload"]))
                    stub.pipelines[name] = d["json_payload"]
                    return self._send(200, _ok({"status": "exists" if same else "success"},
                                               "MLMD pushed successfully"))
                if self.path == "/api/v1/mlmd/pull":
                    name = json.loads(body or b"{}").get("pipeline_name")
                    if name not in stub.pipelines:
                        return self._send(404, _error(404, f"Pipeline {name} not found."))
                    payload = json.loads(stub.pipelines[name])
                    for pipeline in payload.get("Pipeline") or []:
                        pipeline["custom_properties"] = {}
                    return self._send(200, raw=json.dumps(payload).encode())
                # python-env, tensorboard and the other uploads a push may make
                self._send(200, _ok({"status": "success"}))

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
