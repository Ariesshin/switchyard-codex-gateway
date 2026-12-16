"""Bind local HTTP listeners without depending on reverse DNS availability."""
from http.server import HTTPServer
from socketserver import TCPServer, ThreadingMixIn


class LoopbackHTTPServer(HTTPServer):
    def server_bind(self):
        if self.server_address[0] != '127.0.0.1':
            raise ValueError('http_requires_ipv4_loopback')
        # HTTPServer.server_bind calls getfqdn() before listen(). A stalled
        # resolver can outlast the startup budget even for a numeric address.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class ThreadingLoopbackServer(ThreadingMixIn, LoopbackHTTPServer):
    daemon_threads = True
