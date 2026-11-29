#!/usr/bin/env python3
"""gm-uno-gate: the agent's way to LibreOffice's UNO, closed while the human holds it.

  gm-uno-gate --listen SOCKET --target PIPE_NAME --flag FILE

LibreOffice's UNO remote protocol bypasses Wayland and D-Bus: whoever can
connect can edit any open document. So LibreOffice accepts UNO only on a
private pipe (soffice --accept="pipe,name=PIPE_NAME;urp;", a socket at
/tmp/OSL_PIPE_<uid>_PIPE_NAME, hidden from the agent by gm-agent-sandbox's
private /tmp), and the agent connects to this gate instead.
gm-agent-sandbox shows SOCKET inside the sandbox as the pipe "gm-lo", so the
agent uses: uno:pipe,name=gm-lo;urp;StarOffice.ComponentContext

While FILE exists (gm-lockd's hook creates it while the human holds the
app), new connections are refused and open ones are cut: the agent's UNO
calls fail with a DisposedException until the human gives the app back.
"""
import argparse
import os
import socket
import threading
import time


def log(msg):
    print(f"[gm-uno-gate {time.time():.3f}] {msg}", flush=True)


class Gate:
    def __init__(self, a):
        self.target = f"/tmp/OSL_PIPE_{os.getuid()}_{a.target}"
        self.flag = a.flag
        self.conns = set()
        self.lock = threading.Lock()
        threading.Thread(target=self.watch, daemon=True).start()

    def closed(self):
        return os.path.exists(self.flag)

    def watch(self):
        while True:
            if self.closed():
                with self.lock:
                    cut, self.conns = self.conns, set()
                for pair in cut:
                    for s in pair:
                        try:
                            s.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                if cut:
                    log(f"the human holds the app: cut {len(cut)} UNO connection(s)")
            time.sleep(0.2)

    def serve(self, listen):
        if os.path.exists(listen):
            os.unlink(listen)
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(listen)
        srv.listen(16)
        log(f"listening on {listen} -> {self.target}; closed while {self.flag} exists")
        while True:
            c, _ = srv.accept()
            if self.closed():
                log("DENY: UNO connection while the human holds the app")
                c.close()
                continue
            up = socket.socket(socket.AF_UNIX)
            try:
                up.connect(self.target)
            except OSError as e:
                log(f"LibreOffice's pipe unreachable: {e}")
                c.close()
                continue
            pair = (c, up)
            with self.lock:
                self.conns.add(pair)
            for src, dst in ((c, up), (up, c)):
                threading.Thread(target=self.pump, args=(src, dst, pair), daemon=True).start()
            log("UNO connection open")

    def pump(self, src, dst, pair):
        try:
            while True:
                d = src.recv(65536)
                if not d:
                    break
                dst.sendall(d)
        except OSError:
            pass
        for s in pair:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        with self.lock:
            self.conns.discard(pair)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--listen", required=True)
    ap.add_argument("--target", required=True, help="LibreOffice's private UNO pipe name")
    ap.add_argument("--flag", required=True)
    a = ap.parse_args()
    Gate(a).serve(a.listen)


if __name__ == "__main__":
    main()
