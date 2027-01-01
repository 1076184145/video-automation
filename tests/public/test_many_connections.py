"""The page of a job opens many connections at once, also while the computer renders.

The server could keep 5 of them waiting. When a render, the player and the page asked at the same moment, Windows
refused the others; a script of the page that was refused left the page empty until it was loaded again.
"""

from __future__ import annotations

import socket
import threading
from dataclasses import replace

from video_automation.api import create_server

MANY = 40  # several windows, each with the six connections a browser opens


def test_connections_wait_while_the_server_is_busy(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    clients: list[socket.socket] = []
    try:
        for _ in range(MANY):  # nothing accepts them yet
            clients.append(socket.create_connection(server.server_address, timeout=2))
        for client in clients:
            client.settimeout(30)
            client.sendall(f"GET /jobs HTTP/1.1\r\nHost: 127.0.0.1:{server.server_port}\r\nAuthorization: Bearer {server.session_token}\r\nConnection: close\r\n\r\n".encode())
        thread.start()
        assert [client.recv(12).split()[1] for client in clients] == [b"200"] * MANY
    finally:
        for client in clients:
            client.close()
        if thread.ident:
            server.shutdown()
            thread.join()
        server.server_close()
