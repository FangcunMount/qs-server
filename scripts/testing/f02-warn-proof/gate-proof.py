"""Exercise a loopback admission fence in front of the two real fixture sites."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


def exercise_ingress_drain(ports):
    lock = Lock()
    admitted = Event()
    release = Event()
    state = dict(open=True, active=0, forwarded=0, refused=0)
    upstream = {
        'api': (ports['api'][1], '/readyz'),
        'collection': (ports['collection'][1], '/api/v1/assessment-models?keyword=M1%20isolated%20catalog%20fixture'),
    }

    def response(url, method='GET'):
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(Request(url, method=method), timeout=12) as result:
                return result.status
        except HTTPError as err:
            return err.code

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            site = self.path
            with lock:
                allowed = state['open']
                if allowed:
                    state['active'] += 1
                    if state['active'] == len(upstream):
                        admitted.set()
                else:
                    state['refused'] += 1
            if not allowed:
                self.reply(503)
                return
            try:
                if not release.wait(9):
                    self.reply(504)
                    return
                port, path = upstream[site.strip('/')]
                with lock:
                    state['forwarded'] += 1
                self.reply(response(f'http://127.0.0.1:{port}{path}'))
            finally:
                with lock:
                    state['active'] -= 1

        def do_POST(self):
            # Synthetic mutations are sent only after the fence is closed.
            with lock:
                assert not state['open']
                state['refused'] += 1
            self.reply(503)

        def reply(self, code):
            self.send_response(code)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as gate:
        server = Thread(target=gate.serve_forever, daemon=True)
        server.start()
        try:
            prefix = f'http://127.0.0.1:{gate.server_port}'
            with ThreadPoolExecutor(max_workers=len(upstream)) as pool:
                inflight = [pool.submit(response, f'{prefix}/{site}') for site in upstream]
                try:
                    assert admitted.wait(5)
                    with lock:
                        state['open'] = False
                        assert state['active'] == len(upstream)
                    refusals = {site: {method: response(f'{prefix}/{site}', method) for method in ('GET', 'POST')}
                                for site in upstream}
                    assert all(code == 503 for row in refusals.values() for code in row.values())
                    with lock:
                        assert state['forwarded'] == 0 and state['active'] == len(upstream)
                finally:
                    release.set()
                assert [result.result() for result in inflight] == [200] * len(upstream)
                end = time.monotonic() + 3
                while time.monotonic() < end:
                    with lock:
                        if state['active'] == 0:
                            break
                    time.sleep(.01)
                with lock:
                    assert state == dict(open=False, active=0, forwarded=len(upstream), refused=4)
                    return dict(state, refusals=refusals, served_existing=[200, 200], entry='loopback_gate')
        finally:
            gate.shutdown()
            server.join(timeout=2)
