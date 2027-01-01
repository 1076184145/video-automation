"""Authenticated local test clients; negative security tests use raw HTTPConnection."""
from http.client import HTTPConnection


class AuthenticatedConnection(HTTPConnection):
    def __init__(self, server, *, timeout=10):
        super().__init__(*server.server_address, timeout=timeout)
        self._session_token = server.session_token

    def request(self, method, url, body=None, headers=None, *, encode_chunked=False):
        headers = {**(headers or {}), "Authorization": f"Bearer {self._session_token}"}
        return super().request(method, url, body, headers, encode_chunked=encode_chunked)
