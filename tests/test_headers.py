"""Response headers anyone can read off the public site."""

import socket
import threading

from werkzeug.serving import make_server

import app as app_module


def test_server_header_hides_the_stack_version():
    """The Server header must not name the exact Werkzeug or Python version."""
    server = make_server(
        "127.0.0.1",
        0,
        app_module.APP,
        request_handler=app_module.RequestHandler,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(("127.0.0.1", server.server_port)) as client:
            client.sendall(
                b"GET /no-such-path HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
            )
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = client.recv(4096)
                if not chunk:
                    break
                raw += chunk
    finally:
        server.shutdown()
        server.server_close()

    server_line = next(
        line
        for line in raw.decode("latin-1").splitlines()
        if line.lower().startswith("server:")
    )
    assert "Werkzeug" not in server_line
    assert "Python" not in server_line
