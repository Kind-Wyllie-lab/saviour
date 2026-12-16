"""Keyed pull streams on MJPEGStreamServer (/video_feed/<key>,
/snapshot/<key>.jpg): one stream per AudioMoth on the monitor port."""

from src.modules.mjpeg_stream import MJPEGStreamServer


def test_keyed_snapshot_passes_key_and_query():
    seen = []

    def render(key, args):
        seen.append((key, args))
        return b"\xff\xd8jpeg"
    srv = MJPEGStreamServer(render_fn=lambda: b"all", render_key_fn=render)
    r = srv.app.test_client().get("/snapshot/AAAA.jpg?w=300&h=100")
    assert r.status_code == 200 and r.data == b"\xff\xd8jpeg"
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    assert seen == [("AAAA", {"w": "300", "h": "100"})]


def test_keyed_stream_yields_frames_for_that_key():
    srv = MJPEGStreamServer(render_key_fn=lambda key, args: key.encode(), interval=0)
    gen = srv._generate_frames_key("B1", {})
    assert b"B1" in next(gen)
    srv.should_stop = True


def test_keyed_routes_404_without_a_key_renderer():
    c = MJPEGStreamServer(render_fn=lambda: b"x").app.test_client()
    assert c.get("/snapshot/A.jpg").status_code == 404
    assert c.get("/video_feed/A").status_code == 404


def test_keyed_snapshot_503_when_nothing_rendered():
    c = MJPEGStreamServer(render_key_fn=lambda k, a: None).app.test_client()
    assert c.get("/snapshot/A.jpg").status_code == 503
