# -*- coding: utf-8 -*-
"""C 阶段排障：隔离实例连假上游后，模型目录能否取到（定位 503 DSH_AUTH_REQUIRED）。"""
import io
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(SRC)
TMP = os.path.join(ROOT, "临时", "本次2.1.23-20261217", "c6-diag")
PORT = 18867
FAKE_PORT = 18877
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-diag"

sys.path.insert(0, SRC)
from tests.fake_dsh import FakeDsh  # noqa: E402


def call(method, path, body=None, wb=WB, timeout=40):
    data = None
    hdrs = {}
    if wb:
        hdrs["X-Wb-Session-Id"] = wb
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except ValueError:
            return e.code, {}
    except Exception as exc:  # noqa: BLE001
        return -1, {"error": {"code": "CONN_FAIL", "message": str(exc)}}


def main() -> int:
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    data_dir = os.path.join(TMP, "data")
    os.makedirs(data_dir, exist_ok=True)
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": PORT, "apiVersion": "2", "protocolVersion": "2"}, fh)
    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, os.path.join(SRC, "app.py"), "--port", str(PORT),
                             "--data-dir", data_dir, "--no-tray"],
                            cwd=SRC, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 60
        while time.time() < deadline:
            if call("GET", "/status", wb=None, timeout=2)[0] == 200:
                break
            time.sleep(0.4)
        st, conn = call("POST", "/v2/connection",
                        {"browserAccessUrl": fake.access_url()}, timeout=30)
        print("connection: status=%s" % st)
        print("  data:", json.dumps((conn or {}).get("data"), ensure_ascii=False)[:200])
        st, m = call("GET", "/v2/models", timeout=60)
        print("models: status=%s" % st)
        if st != 200:
            print("  err:", json.dumps((m or {}).get("error"), ensure_ascii=False)[:300])
        else:
            d = (m or {}).get("data") or {}
            groups = d.get("groups") or []
            print("  groups=%d default=%s" % (len(groups),
                                              json.dumps(d.get("default"), ensure_ascii=False)))
            for g in groups:
                print("   -", g.get("id"), [x.get("id") for x in (g.get("models") or [])])
        st, c = call("GET", "/v2/config")
        print("config: status=%s roles=%s"
              % (st, json.dumps((((c or {}).get("data") or {}).get("roles")),
                                ensure_ascii=False)[:200]))
        # 直接建 testing 会话
        st, r = call("POST", "/v2/sessions",
                     {"operationId": "op-diag", "workspaceId": "ws-d", "role": "testing"},
                     timeout=90)
        print("sessions: status=%s body=%s"
              % (st, json.dumps(r, ensure_ascii=False)[:300]))
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=15)
        except Exception:  # noqa: BLE001
            proc.kill()
        fake.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
