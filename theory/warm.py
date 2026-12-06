#!/usr/bin/env python3
"""A warm Symbolum check, for writing proofs.

`warm.py serve` starts Symbolum's language server once and keeps it alive;
`warm.py check FILE` sends FILE to it and prints the problems it finds, in
seconds instead of the minutes a batch run spends rebuilding the chain.

It reports problems only. Whether every theorem is proved, and what each one
spends, is check.sh's answer, and that is the one that counts.

The server rechecks every open document of a directory when one of them
changes (Symbolum's docs/language.md, "In an editor").

The socket lives in a directory only its owner can enter: XDG_RUNTIME_DIR
when the session has one, otherwise a private directory under the system's
temporary directory. A socket in a directory others can write could be
bound first by someone else, who would then answer every check.
SYMBOLUM_WARM_SOCKET overrides the path.
"""

import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time

SERVER = os.path.join(os.environ["SYMBOLUM_HOME"], "bin", "symbolum-language-server")


def _socket_path() -> str:
    explicit = os.environ.get("SYMBOLUM_WARM_SOCKET")
    if explicit:
        return explicit
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base:
        base = os.path.join(tempfile.gettempdir(), f"symbolum-warm-{os.getuid()}")
        os.makedirs(base, mode=0o700, exist_ok=True)
        st = os.stat(base)
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            sys.exit(f"{base} is not a private directory of this user")
    return os.path.join(base, "symbolum-warm.sock")


SOCK = _socket_path()


def _content_length(header: bytes) -> int:
    for line in header.decode().split("\r\n"):
        name, _, value = line.partition(":")
        if name.strip().lower() == "content-length":
            return int(value)
    raise ValueError(f"no Content-Length in {header!r}")


def serve() -> None:
    with open(SOCK + ".log", "wb") as log:
        # SERVER is the user's own Symbolum distribution, named by SYMBOLUM_HOME.
        p = subprocess.Popen(  # noqa: S603
            [SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log
        )
    if p.stdin is None or p.stdout is None:
        sys.exit("the language server has no pipes")
    stdin, stdout = p.stdin, p.stdout
    cond = threading.Condition()
    diags: dict[str, tuple[int | None, list[dict]]] = {}
    versions: dict[str, int] = {}

    def send(msg: dict) -> None:
        b = json.dumps(msg).encode()
        stdin.write(b"Content-Length: %d\r\n\r\n" % len(b) + b)
        stdin.flush()

    def reader() -> None:
        while True:
            header = b""
            while not header.endswith(b"\r\n\r\n"):
                c = stdout.read(1)
                if not c:
                    return
                header += c
            m = json.loads(stdout.read(_content_length(header)))
            if m.get("method") == "textDocument/publishDiagnostics":
                params = m["params"]
                with cond:
                    diags[params["uri"]] = (params.get("version"), params["diagnostics"])
                    cond.notify_all()
            elif "id" in m and "method" in m:
                send({"jsonrpc": "2.0", "id": m["id"], "result": None})

    threading.Thread(target=reader, daemon=True).start()
    send(
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {"processId": os.getpid(), "rootUri": None, "capabilities": {}},
        }
    )
    send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    s = socket.socket(socket.AF_UNIX)
    s.bind(SOCK)
    s.listen()
    print("ready", flush=True)
    while True:
        c, _ = s.accept()
        with c:
            path = c.recv(4096).decode().strip()
            uri = pathlib.Path(path).resolve().as_uri()
            text = pathlib.Path(path).read_text()
            with cond:
                v = versions.get(uri, 0) + 1
                versions[uri] = v
                diags.pop(uri, None)
            t0 = time.time()
            if v == 1:
                doc = {"uri": uri, "languageId": "symbolum", "version": v, "text": text}
                send(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didOpen",
                        "params": {"textDocument": doc},
                    }
                )
            else:
                send(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didChange",
                        "params": {
                            "textDocument": {"uri": uri, "version": v},
                            "contentChanges": [{"text": text}],
                        },
                    }
                )

            # The diagnostics of this version, not of one sent before it: a
            # server that names no version is taken at its word.
            def arrived(uri: str = uri, v: int = v) -> bool:
                return uri in diags and diags[uri][0] in (v, None)

            with cond:
                done = cond.wait_for(arrived, timeout=1800)
                got = diags[uri][1] if done else None
            out = {
                "seconds": round(time.time() - t0, 1),
                "timed_out": not done,
                "diagnostics": [
                    {"line": d["range"]["start"]["line"] + 1, "message": d["message"]}
                    for d in (got or [])
                ],
            }
            c.sendall(json.dumps(out, ensure_ascii=False).encode())


def check(path: str) -> None:
    with socket.socket(socket.AF_UNIX) as c:
        c.connect(SOCK)
        c.sendall(os.path.abspath(path).encode())
        c.shutdown(socket.SHUT_WR)
        buf = b""
        while chunk := c.recv(65536):
            buf += chunk
    o = json.loads(buf)
    if o["timed_out"]:
        sys.exit(f"no answer after {o['seconds']}s")
    print(f"{o['seconds']}s, {len(o['diagnostics'])} problems")
    for d in o["diagnostics"]:
        print(f"line {d['line']}: {d['message']}\n")


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "serve":
        serve()
    elif len(sys.argv) == 3 and sys.argv[1] == "check":
        check(sys.argv[2])
    else:
        sys.exit("usage: warm.py serve | warm.py check FILE")
