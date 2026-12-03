"""HTTP server and WebSocket connection for the execution daemon."""

import asyncio
import collections
import queue
import socket
import threading
from urllib.parse import urlsplit

import msgspec
from aiohttp import WSMsgType, web

from nicos.protocols.daemon import CloseConnection, ProtocolError, \
    websocket as wire
from nicos.services.daemon.handler import ConnectionHandler
from nicos.services.daemon.mcp import McpEndpoint
from nicos.services.daemon.mcp_tools import TOOLS as MCP_TOOLS
from nicos.utils import createThread

OUTGOING_BYTES_LIMIT = 100 * 1024 * 1024
WRITE_TIMEOUT = 60


def _blob(blob):
    # The encoder copies contiguous buffers directly into its output.
    if isinstance(blob, bytes):
        return blob
    view = memoryview(blob)
    return view if view.c_contiguous else view.tobytes()


def encode_event(event, data, blobs, encoding):
    """Encode an event message, or an error message if it can't be encoded."""
    try:
        packed = wire.pack_payload(data, encoding)
        return wire.encode(wire.Event(event, packed, [_blob(b) for b in blobs]),
                           encoding)
    except Exception as err:
        return wire.encode(wire.EventError(event, str(err)), encoding)


class Server:
    """Serve HTTP routes and authenticated daemon WebSockets on one port."""

    def __init__(self, daemon, address):
        self.daemon = daemon
        self.address = address
        self.handlers = set()
        self.lock = threading.Lock()
        self.next_ident = 0
        self.loop = None
        self.runner = None

    def bind(self):
        """Create the event loop and bind the listening socket."""
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        app = web.Application()
        app.router.add_get(wire.WS_PATH, self.websocket)
        app.router.add_get('/healthz', self.health)
        self.mcp = McpEndpoint(self.daemon, MCP_TOOLS)
        app.router.add_post('/mcp', self.mcp_request)
        self.runner = web.AppRunner(app)

        async def setup():
            await self.runner.setup()
            host, port = self.address
            site = web.TCPSite(self.runner, socket.gethostbyname(host), port)
            await site.start()

        self.loop.run_until_complete(setup())

    def serve_forever(self):
        try:
            self.loop.run_forever()
        finally:
            self.loop.run_until_complete(self._shutdown())
            self.loop.close()
            self.loop = None

    async def health(self, request):
        return web.Response(text='ok')

    def _check_origin(self, request):
        """Reject cross-origin requests, e.g. from a web page in a browser."""
        origin = request.headers.get('Origin')
        if origin and urlsplit(origin).netloc != request.host:
            raise web.HTTPForbidden(text='cross-origin request denied')

    async def mcp_request(self, request):
        self._check_origin(request)
        return await self.mcp.handle(request)

    async def websocket(self, request):
        self._check_origin(request)
        host = request.remote or ''
        offered = [part.strip() for part in
                   request.headers.get('Sec-WebSocket-Protocol', '').split(',')]
        if not any(proto in offered for proto in wire.SUBPROTOCOLS):
            raise web.HTTPBadRequest(text='NICOS WebSocket subprotocol required')
        ws = web.WebSocketResponse(protocols=wire.SUBPROTOCOLS,
                                   heartbeat=30,
                                   max_msg_size=128 * 1024 * 1024)
        await ws.prepare(request)
        encoding = 'json' if ws.ws_protocol == wire.SUBPROTOCOLS[1] else 'msgpack'
        handler = Handler(self, ws, host, encoding)
        with self.lock:
            self.next_ident += 1
            handler.setIdent(self.next_ident)
            self.handlers.add(handler)
        handler.worker = createThread('daemon handler %d' % handler.ident,
                                      handler.handle_loop)
        writer = asyncio.create_task(handler.write_loop())
        try:
            async for msg in ws:
                if msg.type not in (WSMsgType.BINARY, WSMsgType.TEXT):
                    continue
                if (encoding == 'json') != (msg.type == WSMsgType.TEXT):
                    raise ProtocolError('wrong WebSocket frame type')
                command = wire.decode(msg.data, encoding)
                if not isinstance(command, wire.Command):
                    raise ProtocolError('expected command')
                if command.id <= 0:
                    raise ProtocolError('invalid request ID')
                if handler.awaiting_reply:
                    raise ProtocolError('command already pending')
                if command.name not in handler.commands:
                    handler.reply_error(command.id, 'unknown command')
                    continue
                handler.awaiting_reply = True
                # Payloads are unpacked in the handler thread: unpickling can
                # be arbitrarily slow and must not stall other connections.
                handler.commands_in.put((command.id, command.name, command.args))
        except (ProtocolError, ValueError, TypeError,
                msgspec.DecodeError) as err:
            handler.close()
            handler.log.warning('protocol error: %s', err)
        finally:
            handler.close()
            with self.lock:
                self.handlers.discard(handler)
            await writer
            await ws.close()
        return ws

    def emit(self, event, data, blobs, handler=None):
        with self.lock:
            targets = [handler] if handler else list(self.handlers)
        # Serialize at most once per encoding, and only for interested
        # clients, since this runs in the emitting (e.g. script) thread.
        encoded = {}
        for target in targets:
            if not target.wants_event(event):
                continue
            try:
                if target.encoding not in encoded:
                    encoded[target.encoding] = encode_event(
                        event, data, blobs, target.encoding)
                target.enqueue_encoded(encoded[target.encoding], False)
            except Exception:
                # Event delivery must never interrupt the measurement thread.
                try:
                    target.close()
                except Exception:
                    pass
                self.daemon.log.exception('closing failed daemon client')

    def stop(self):
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)

    async def _shutdown(self):
        with self.lock:
            handlers = list(self.handlers)
        for handler in handlers:
            handler.close()
        if self.runner:
            await self.runner.cleanup()


class Handler(ConnectionHandler):
    """Bridge the blocking NICOS command handler to one WebSocket."""

    from nicos.services.daemon.handler import command_wrappers as commands

    def __init__(self, server, ws, host, encoding):
        super().__init__(server.daemon)
        self.server = server
        self.ws = ws
        self.client = host
        self.encoding = encoding
        self.commands_in = queue.Queue()
        # Only accessed on the event loop.  Replies are sent before queued
        # events, so that a command's reply isn't stuck behind an event backlog.
        self.out_replies = collections.deque()
        self.out_events = collections.deque()
        self.out_wakeup = asyncio.Event()
        self.out_closing = False
        self.close_task = None
        self.out_bytes = 0
        self.out_lock = threading.Lock()
        self.request_id = 0
        self.awaiting_reply = False
        self.authenticated = False
        self.closed = False
        self.close_lock = threading.Lock()

    def get_version(self):
        return wire.PROTO_VERSION

    def handle_loop(self):
        try:
            self.handle()
        except CloseConnection:
            pass
        except Exception:
            self.log.exception('unexpected handler error')
        finally:
            # Flush pending replies, e.g. the reason for a failed login.
            self.close(flush=True)

    def recv_command(self):
        while True:
            item = self.commands_in.get()
            if item is None:
                raise CloseConnection
            self.request_id, name, payload = item
            try:
                args = wire.unpack_payload(payload, self.encoding,
                                           allow_pickle=self.authenticated)
                if not isinstance(args, list):
                    raise ProtocolError('command arguments must be a list')
            except Exception as err:
                self.log.warning('invalid arguments for command %r: %s',
                                 name, err)
                self.send_error_reply('invalid command arguments: %s' % err)
                continue
            return name, args

    def send_ok_reply(self, payload):
        try:
            packed = wire.pack_payload(payload, self.encoding)
        except Exception as err:
            self.send_error_reply(str(err))
            return
        if self.request_id == 0:
            self.enqueue(wire.Banner(packed))
        else:
            self.enqueue(wire.Reply(self.request_id, True, packed))

    def send_error_reply(self, reason):
        self.enqueue(wire.Reply(self.request_id, False,
                                wire.pack_payload(reason, self.encoding)))

    def reply_error(self, request_id, reason):
        self.enqueue(wire.Reply(request_id, False,
                                wire.pack_payload(reason, self.encoding)))

    def wants_event(self, event):
        return self.authenticated and not self.closed and \
            event not in self.event_mask

    def enqueue(self, message):
        self.enqueue_encoded(wire.encode(message, self.encoding),
                             isinstance(message, wire.Reply))

    def enqueue_encoded(self, encoded, is_reply):
        loop = self.server.loop
        if self.closed or not loop:
            return
        with self.out_lock:
            if self.out_bytes + len(encoded) > OUTGOING_BYTES_LIMIT:
                overflow = True
            else:
                overflow = False
                self.out_bytes += len(encoded)
        if overflow:
            self.close()
            self.log.warning('outgoing queue full, closing connection')
            return
        try:
            loop.call_soon_threadsafe(self._enqueue_on_loop, encoded, is_reply)
        except RuntimeError:
            with self.out_lock:
                self.out_bytes -= len(encoded)

    def _enqueue_on_loop(self, encoded, is_reply):
        # Messages enqueued before close() still arrive here before
        # _close_on_loop, so a flushing close can deliver them.
        if self.out_closing:
            self._discard([encoded])
            return
        if is_reply:
            self.awaiting_reply = False
            self.out_replies.append(encoded)
        else:
            self.out_events.append(encoded)
        self.out_wakeup.set()

    def _discard(self, messages):
        with self.out_lock:
            self.out_bytes -= sum(len(data) for data in messages)

    async def write_loop(self):
        try:
            while True:
                if self.out_replies:
                    data = self.out_replies.popleft()
                elif self.out_events and not self.out_closing:
                    data = self.out_events.popleft()
                elif self.out_closing:
                    break
                else:
                    self.out_wakeup.clear()
                    await self.out_wakeup.wait()
                    continue
                try:
                    if self.encoding == 'json':
                        await asyncio.wait_for(self.ws.send_str(data), timeout=WRITE_TIMEOUT)
                    else:
                        await asyncio.wait_for(self.ws.send_bytes(data), timeout=WRITE_TIMEOUT)
                except Exception:
                    self.close()
                    break
                finally:
                    self._discard([data])
        finally:
            self._discard(self.out_replies)
            self._discard(self.out_events)
            self.out_replies.clear()
            self.out_events.clear()
            await self._close_socket()

    def close(self, flush=False):
        """Close the connection.

        With *flush*, already enqueued replies are sent before closing.
        """
        with self.close_lock:
            if self.closed:
                return
            self.closed = True
        self.commands_in.put(None)
        loop = self.server.loop
        if loop and loop.is_running():
            try:
                loop.call_soon_threadsafe(self._close_on_loop, flush)
            except RuntimeError:
                pass

    def _close_on_loop(self, flush):
        self.out_closing = True
        self.out_wakeup.set()
        if not flush:
            self._discard(self.out_replies)
            self.out_replies.clear()
            # Also abort a write that may be blocked on a slow client.
            self.close_task = asyncio.create_task(self._close_socket())

    async def _close_socket(self):
        try:
            await self.ws.close()
        except (OSError, ConnectionError, RuntimeError):
            pass
