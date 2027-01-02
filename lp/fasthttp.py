"""ThreadingHTTPServer without the reverse DNS lookup in HTTPServer.server_bind.

http.server.HTTPServer.server_bind calls socket.getfqdn(host) only to fill server_name, which nothing here uses. On some
Macs (and the macOS CI runners) that reverse lookup of 127.0.0.1 takes 5-35 s, so a local server looked hung at start.
"""
import socketserver
from http.server import ThreadingHTTPServer


class FastHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name, self.server_port = str(host), port
