"""Networking of the discovery builders: kept connections, reopening, timeouts, the shared Deezer limit, a host that is
left out, and picks that do not depend on the order of the answers. A local HTTP server or fakes; nothing leaves the PC.
Run: python3 -I -m unittest discover -s tests   (from FoundFM/)"""
import json
import os
import random
import sys
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import deezer  # noqa: E402
import playlists as pl  # noqa: E402
import test_playlists as tp  # noqa: E402

NO_PROXY = {k: "" for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")}


class Server(ThreadingHTTPServer):
    """Counts connections; `script` holds what to do with the next requests: "ok" (default), "drop" (answer, then
    close without saying so), "hang", "cut" (half an answer), or a status code."""
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.connections, self.paths, self.script, self.release = 0, [], [], threading.Event()
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):
        pass

    def stop(self):
        self.release.set()
        self.shutdown()
        self.server_close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.server.connections += 1

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.paths.append(self.path)
        do = self.server.script.pop(0) if self.server.script else "ok"
        if do == "hang":
            self.server.release.wait(20)
            self.close_connection = True
            return
        body = json.dumps({"data": [], "path": self.path}).encode()
        self.send_response(do if isinstance(do, int) else 200)
        if do == 302:
            self.send_header("Location", "/moved")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body[:5] if do == "cut" else body)
        self.close_connection = do in ("drop", "cut")


class TestConnections(tp.Base):
    def setUp(self):
        super().setUp()
        pl._http = self.saved_pl[1]            # the real one, against the local server
        self.srv = Server()
        self.addCleanup(self.srv.stop)
        env = mock.patch.dict(os.environ, NO_PROXY)
        env.start()
        self.addCleanup(env.stop)
        for name, value in (("DEEZER", self.srv.url), ("_idle", {})):
            p = mock.patch.object(pl, name, value)
            p.start()
            self.addCleanup(p.stop)
        pl._db().close()

    def get(self, net, i):
        return net.get(f"{self.srv.url}/artist/{i}/top?limit=10")

    def test_one_connection_serves_many_requests(self):
        with pl.Net() as net:
            for i in range(5):
                self.assertEqual(self.get(net, i)["path"], f"/artist/{i}/top?limit=10")
        self.assertEqual((self.srv.connections, len(self.srv.paths)), (1, 5))
        self.assertEqual(pl._idle[("http", self.srv.url[7:])], [])     # closed with the build

    def test_a_dropped_connection_is_reopened_without_a_failure(self):
        self.srv.script = ["drop"]
        with pl.Net() as net:
            self.get(net, 1)
            time.sleep(0.1)                    # the server's FIN arrives
            self.sleeps.clear()
            self.assertEqual(self.get(net, 2)["path"], "/artist/2/top?limit=10")
            self.assertEqual((net.errors, net.fails[self.srv.url[7:]]), (0, 0))
        self.assertEqual(self.srv.connections, 2)
        self.assertLess(max(self.sleeps, default=0), 1)                 # no back-off, only the gap

    def test_a_hung_request_is_dropped_and_asked_again_on_a_new_connection(self):
        with mock.patch.object(pl, "TIMEOUTS", (0.3, 0.3, 5, 5, 5)), pl.Net() as net:
            self.get(net, 1)
            self.srv.script = ["hang", "hang"]
            t = time.perf_counter()
            self.assertEqual(self.get(net, 2)["path"], "/artist/2/top?limit=10")
            self.assertLess(time.perf_counter() - t, 3)
        self.assertEqual(self.srv.connections, 3)
        self.assertLess(max(self.sleeps, default=0), 1)                 # asked again at once

    def test_half_an_answer_is_a_network_error_and_retried(self):
        self.srv.script = ["cut"]
        with pl.Net() as net:
            self.assertEqual(self.get(net, 1)["path"], "/artist/1/top?limit=10")

    def test_http_errors_and_redirects(self):
        self.srv.script = [404, 302, 302]      # the redirect is asked again through urllib, which follows it
        self.assertEqual(pl._http(self.srv.url + "/a", 5)[0], 404)
        s, _, raw = pl._http(self.srv.url + "/b", 5)
        self.assertEqual((s, json.loads(raw)["path"]), (200, "/moved"))

    def test_behind_a_proxy_requests_go_through_it(self):
        self.addCleanup(urllib.request.install_opener, None)
        urllib.request.install_opener(None)    # urllib remembers the proxies of its first request
        with mock.patch.dict(os.environ, {"http_proxy": self.srv.url, "HTTP_PROXY": self.srv.url, "no_proxy": "",
                                          "NO_PROXY": ""}):
            s, _, raw = pl._http("http://discovery.invalid/x?y=1", 5)
        self.assertEqual((s, json.loads(raw)["path"]), (200, "http://discovery.invalid/x?y=1"))
        self.assertEqual(self.srv.paths, ["http://discovery.invalid/x?y=1"])


class TestLimits(tp.Base):
    def test_deezer_limit_holds_for_builder_and_worker_together(self):
        """Real threads on a shared fake clock: 4 builder threads and the background worker ask as fast as they can."""
        now, starts, lock = [1000.0], [], threading.Lock()

        def sleep(s):
            with lock:
                now[0] += s

        def http(url, timeout):
            starts.append(now[0])
            return 200, {}, b'{"data":[]}'
        pl._db().close()
        with mock.patch.object(time, "monotonic", lambda: now[0]), mock.patch.object(pl, "_sleep", sleep), \
                mock.patch.object(deezer.turn, "__defaults__", (sleep,)), mock.patch.object(pl, "_http", http), \
                mock.patch.object(deezer, "_open", lambda url: http(url, 0) and {}), pl.Net() as net:
            deezer._last[0] = 0.0
            worker = threading.Thread(target=lambda: [deezer._get(f"/artist/{i}") for i in range(60)])
            worker.start()
            net.pool.map(lambda i: net.get(f"{pl.DEEZER}/artist/{i}/top"), range(200))
            worker.join()
        self.assertEqual(len(starts), 260)
        self.assertGreaterEqual(now[0] - 1000.0, 259 * deezer.GAP - 1e-6)      # one start per GAP over all threads
        # `starts` is read after the turn was given, so allow the 5 threads a start of slack each
        busiest = max(sum(1 for y in starts if x <= y < x + 5) for x in starts)
        self.assertLessEqual(busiest, 5 / deezer.GAP + 5)
        self.assertLess(busiest, 50)

    def test_listenbrainz_gets_one_request_at_a_time_and_a_second_after_each(self):
        """Opening a connection may take seconds: the calls must still reach the server a second apart."""
        spans = []

        def http(url, timeout):
            t = time.monotonic()
            self.nap(3 if len(spans) % 4 == 0 else 0)            # every fourth one opens a connection first
            spans.append((t, time.monotonic()))
            return 200, {}, b"[]"
        pl._http = http
        pl._db().close()
        with pl.Net() as net:
            net.pool.map(lambda i: net.tags(f"m{i}"), range(20))
        self.assertEqual(len(spans), 20)
        for (_, end), (start, _) in zip(spans, spans[1:]):
            self.assertGreaterEqual(start - end, pl.GAP - 1e-6)

    def test_requests_run_in_parallel(self):
        together = threading.Barrier(pl.PARALLEL)          # passes only when all threads are inside a request

        def http(url, timeout):
            together.wait(10)
            return 200, {}, b'{"data":[]}'
        pl._http = http
        pl._db().close()
        with pl.Net() as net:
            net.pool.map(lambda i: net.get(f"{pl.DEEZER}/artist/{i}/top"), range(pl.PARALLEL))
        self.assertFalse(together.broken)

    def test_quota_answer_pauses_every_thread(self):
        pl._db().close()
        self.web.forced = [(200, {}, b'{"error":{"code":4}}')]
        with pl.Net() as net:
            net.get(f"{pl.DEEZER}/artist/1/top")
            self.assertGreaterEqual(max(self.sleeps), 1.5)
            net._back_off("api.deezer.com", 30)
            self.sleeps.clear()
            net.get(f"{pl.DEEZER}/artist/2/top")           # another URL
        self.assertGreater(max(self.sleeps), 29)


class TestTimeouts(tp.Base):
    HOST = "api.deezer.com"

    def fail(self, error, net, urls, side_by_side=False):
        """Ask `urls`, every request failing with `error` -> the timeouts used."""
        used, gate = [], threading.Barrier(len(urls)) if side_by_side else None

        def http(url, timeout):
            used.append(timeout)
            if isinstance(error, TimeoutError):
                if gate and len(used) <= len(urls):
                    gate.wait(10)
                self.skew += timeout / (len(urls) if side_by_side else 1)
            raise error
        pl._http = http

        def ask(u):
            with self.assertRaises(pl.SourceError):
                net.get(u)
        net.pool.map(ask, urls) if side_by_side else [ask(u) for u in urls]
        return used

    def test_patience_with_a_hanging_host_is_not_shorter_than_before(self):
        pl._db().close()
        self.assertLess(pl.TIMEOUTS[0], 30)
        self.assertEqual(max(pl.TIMEOUTS), 30)             # a slow answer that made it before still makes it
        with pl.Net() as net:
            t = time.monotonic()
            self.assertEqual(self.fail(TimeoutError("timed out"), net, [f"{pl.DEEZER}/1"]), list(pl.TIMEOUTS))
            self.assertGreaterEqual(time.monotonic() - t, 3 * 30 + 2 + 4)      # the old 3 tries
            self.assertNotIn(self.HOST, net.down)

    def test_refused_connections_still_give_up_after_three_tries(self):
        pl._db().close()
        with pl.Net() as net:
            self.assertEqual(len(self.fail(ConnectionRefusedError(), net, [f"{pl.DEEZER}/1"])), 3)

    def test_host_left_out_after_three_failures_in_a_row(self):
        pl._db().close()
        with pl.Net() as net:
            self.fail(ConnectionRefusedError(), net, [f"{pl.DEEZER}/{i}" for i in range(2)])
            pl._http = self.web
            net.get(f"{pl.DEEZER}/artist/5/top")            # an answer in between: counting starts again
            self.fail(ConnectionRefusedError(), net, [f"{pl.DEEZER}/{i}" for i in range(2)])
            self.assertNotIn(self.HOST, net.down)
            self.fail(ConnectionRefusedError(), net, [f"{pl.DEEZER}/9"])
            self.assertIn(self.HOST, net.down)
            self.assertEqual(self.fail(ConnectionRefusedError(), net, [f"{pl.DEEZER}/10"]), [])   # not asked again

    def test_dead_listenbrainz_is_left_out_as_soon_as_before(self):
        """Its URLs wait for each other, retries included, so four threads do not stretch the outage."""
        pl._db().close()
        with pl.Net() as net:
            t, used = time.monotonic(), []

            def http(url, timeout):
                used.append(timeout)
                self.nap(timeout)
                raise TimeoutError("timed out")
            pl._http = http

            def ask(i):
                with self.assertRaises(pl.SourceError):
                    net.tags(f"m{i}")
            net.pool.map(ask, range(12))
            self.assertEqual(net.down, {"api.listenbrainz.org"})
            self.assertEqual(used, list(pl.TIMEOUTS) * 3)
            self.assertLess(time.monotonic() - t, 330)             # 3 x 96 s before

    def test_one_outage_seen_by_all_threads_counts_once(self):
        pl._db().close()
        with pl.Net() as net:
            self.fail(TimeoutError("timed out"), net, [f"{pl.DEEZER}/{i}" for i in range(pl.PARALLEL)], True)
            self.assertEqual((net.fails[self.HOST], net.down), (1, set()))

    def test_one_bad_url_asked_again_counts_once(self):
        pl._db().close()
        with pl.Net() as net:
            self.fail(ConnectionRefusedError(), net, [f"{pl.DEEZER}/1"] * pl.NET_FAILS)
            self.assertEqual((net.fails[self.HOST], net.down), (1, set()))
            self.fail(ConnectionRefusedError(), net, [f"{pl.DEEZER}/{i}" for i in (2, 3)])
            self.assertIn(self.HOST, net.down)


class TestSamePicks(tp.DiscoverBase):
    def test_order_of_the_answers_does_not_matter(self):
        w = self.web
        for i in range(30):                                # a second step with genres from both sources
            w.artist(f"Far {i}", fans=300 + i, mbid=f"m-far{i}" if i % 2 else None, tags=["jazz"] if i % 4 == 1 else [])
        for i in range(1, 7):
            w.related[w.artists[f"New A{i}"][0]] = [f"Far {j}" for j in range(i, 30, 5)]
            w.similar[f"m-New B{i}"] = [(f"Far {j}", f"m-far{j}", .5) for j in range(1, 30, 2 * i)]
        rules = dict(mode="discover", artists=["Seed One", "Seed Two"], per_artist=1, per_seed=9, per_genre=6,
                     min_fans=0, hops=2, size=14)

        def build(name, parallel, delays):
            def http(url, timeout):
                time.sleep(delays.random() * 0.01 if delays else 0)
                return w(url)
            pl._http = http
            with mock.patch.object(pl, "PARALLEL", parallel), mock.patch.object(pl, "AHEAD", 8 if delays else 1):
                p = self.run_rules(rules, name=name, seed=5)
            c = tp.sqlite3.connect(pl.PL_DB)
            c.execute("DELETE FROM http_cache")
            c.commit()
            c.close()
            return p["tracks"]
        serial = build("t0", 1, None)
        self.assertGreater(len(serial), 8)
        for n in range(4):
            self.assertEqual(build(f"t{n + 1}", 4, random.Random(n)), serial)


if __name__ == "__main__":
    unittest.main()
