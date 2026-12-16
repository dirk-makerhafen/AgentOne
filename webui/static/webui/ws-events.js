/* EventSource-shaped WebSocket transport for htmx's `sse:` triggers.
 *
 * The server publishes observable keys as small JSON frames on one WebSocket
 * per tab (see webui/core/events.py).  This shim lets the vendored sse.js
 * extension and every existing `hx-trigger="sse:<key>"` component stay exactly
 * as they are: htmx calls htmx.createEventSource(url), gets an object with the
 * EventSource API, and receives a MessageEvent whose `type` is the key and
 * whose `data` is the JSON hint.
 *
 * Why not a real EventSource?  Chrome counts open EventSource streams against
 * its six-per-origin HTTP/1.1 connection pool, so the 5th/6th tab starves new
 * document and component requests.  WebSockets use a separate, much larger
 * per-host pool (255 in Chromium, 200 in Firefox).
 */
(function () {
    'use strict';

    if (!window.htmx) return;

    function wsUrl(url) {
        var parsed = new URL(url, window.location.href);
        // Pages are served by Granian WSGI (no WebSocket support); the event
        // stream lives on dedicated ASGI ports — plain ws on 8003 for http
        // pages, TLS wss on 8004 for https pages (see `server run`).
        if (parsed.protocol === 'https:') {
            parsed.protocol = 'wss:';
            parsed.port = '8004';
        } else {
            parsed.protocol = 'ws:';
            parsed.port = '8003';
        }
        return parsed.href;
    }

    // How long a tab may stay hidden before its events stop being
    // dispatched (see _dispatch). Short switches back and forth never
    // reach it, so they see no disruption at all.
    var HIDDEN_GRACE_MS = 15000;

    // Minimum interval between dispatches of the same event key. The first
    // event after an idle gap goes out immediately (leading edge); further
    // events for the key inside the window are coalesced into one trailing
    // dispatch carrying the latest payload. During publish storms (e.g. a
    // workflow fanning out hundreds of calls) this caps each component's
    // refetch rate instead of letting htmx fire overlapping requests the
    // server cannot abort — aborted builds still burn full render CPU.
    var COALESCE_MS = 500;

    // EventSource's readyState constants: CONNECTING=0, OPEN=1, CLOSED=2.
    // During an internal reconnect we stay at 0, like a native EventSource,
    // so sse.js does not open a second socket alongside the retrying one.
    function WsEventSource(url) {
        this.url = url;
        this.readyState = 0;
        this.onopen = null;
        this.onerror = null;
        this._listeners = Object.create(null);
        this._retry = 0;
        this._closed = false;
        // Events that arrived while the tab was hidden past the grace
        // period, keyed by event name (latest payload wins). Replayed once,
        // deduplicated, on return — see _dispatch.
        this._dropped = Object.create(null);
        this._paused = false;     // gating active (hidden > HIDDEN_GRACE_MS)
        this._pauseTimer = null;  // pending gating activation
        this._lastDelivered = Object.create(null); // key -> last dispatch time
        this._pending = Object.create(null);       // key -> {data, timer}
        var self = this;
        this._onVisibility = function () {
            if (document.hidden) {
                if (!self._paused && !self._pauseTimer) {
                    self._pauseTimer = window.setTimeout(function () {
                        self._pauseTimer = null;
                        if (document.hidden) self._paused = true;
                    }, HIDDEN_GRACE_MS);
                }
            } else {
                if (self._pauseTimer) {
                    window.clearTimeout(self._pauseTimer);
                    self._pauseTimer = null;
                }
                self._paused = false;
                self._flushDropped();
            }
        };
        // visibilitychange covers tab/window switches; pageshow covers
        // bfcache restores, which may not fire it cleanly.
        document.addEventListener('visibilitychange', this._onVisibility);
        window.addEventListener('pageshow', this._onVisibility);
        this._connect();
    }

    WsEventSource.prototype._connect = function () {
        if (this._closed) return;
        var socket;
        try {
            socket = new WebSocket(wsUrl(this.url));
        } catch (err) {
            this._retryLater();
            return;
        }
        var self = this;
        this._socket = socket;

        socket.onopen = function (evt) {
            if (self._socket !== socket || self._closed) return;
            self.readyState = 1;
            self._retry = 0;
            if (self.onopen) self.onopen(evt);
        };
        socket.onmessage = function (evt) {
            if (self._socket !== socket || self._closed) return;
            var payload;
            try { payload = JSON.parse(evt.data); } catch (err) { return; }
            if (!payload || typeof payload.event !== 'string') return;
            self._dispatch(payload.event, payload.data === undefined ? '{}' : payload.data);
        };
        socket.onerror = function (evt) {
            if (self._socket !== socket || self._closed) return;
            if (self.onerror) self.onerror(evt);
        };
        socket.onclose = function (evt) {
            if (self._socket !== socket || self._closed) return;
            self._socket = null;
            // 4400/4401 are deliberate server rejections (bad/missing client
            // id or unauthenticated user). Retrying only hammers the server;
            // like a native EventSource on a 401/403, stay closed.
            if (evt.code === 4400 || evt.code === 4401) {
                self.readyState = 2;
                self.close();
                return;
            }
            self.readyState = 0;  // reconnecting, not permanently closed
            if (self.onerror) self.onerror(evt);
            self._retryLater();
        };
    };

    WsEventSource.prototype._retryLater = function () {
        if (this._closed || this._retryTimer) return;
        this._retry = Math.min(this._retry + 1, 5);
        var delay = Math.min(500 * Math.pow(2, this._retry - 1), 10000);
        var self = this;
        this._retryTimer = window.setTimeout(function () {
            self._retryTimer = null;
            self._connect();
        }, delay);
    };

    WsEventSource.prototype._dispatch = function (name, data) {
        // Tabs hidden past the grace period: rendering components nobody
        // can see is the main cost of leaving many tabs open (browsers
        // throttle timers, not WebSocket callbacks or htmx fetches). Record
        // the key instead of dispatching; _flushDropped replays each
        // distinct key once when visible again, so only components whose
        // inputs changed refetch. The socket, server watch set and
        // heartbeat stay untouched, and tabs hidden for less than the
        // grace period dispatch normally throughout.
        if (document.hidden && this._paused) {
            this._dropped[name] = data;
            return;
        }
        var now = Date.now();
        var elapsed = now - (this._lastDelivered[name] || 0);
        if (elapsed >= COALESCE_MS) {
            // Leading edge. Clear any coalesced remainder: this payload is
            // newer, and the trailing timer would only re-deliver stale news.
            var pending = this._pending[name];
            if (pending) {
                window.clearTimeout(pending.timer);
                delete this._pending[name];
            }
            this._lastDelivered[name] = now;
            this._deliver(name, data);
            return;
        }
        // Inside the cooldown: record (latest wins) and ensure exactly one
        // trailing dispatch at the end of the window.
        var entry = this._pending[name];
        if (!entry) {
            entry = this._pending[name] = { data: data, timer: null };
            var self = this;
            entry.timer = window.setTimeout(function () {
                var p = self._pending[name];
                if (!p) return;
                delete self._pending[name];
                // Re-enter _dispatch so hidden-gating and the cooldown
                // check apply exactly as for a live frame.
                self._dispatch(name, p.data);
            }, COALESCE_MS - elapsed);
        } else {
            entry.data = data;
        }
    };

    WsEventSource.prototype._deliver = function (name, data) {
        var listeners = this._listeners[name];
        if (!listeners || !listeners.length) return;
        var event = new MessageEvent(name, { data: String(data) });
        listeners.slice().forEach(function (fn) { fn(event); });
    };

    WsEventSource.prototype._flushDropped = function () {
        if (this._closed) return;
        var dropped = this._dropped;
        this._dropped = Object.create(null);
        var self = this;
        var now = Date.now();
        Object.keys(dropped).forEach(function (name) {
            // The replay supersedes any coalesced pending payload for the
            // key; restart its cooldown from the replay.
            var pending = self._pending[name];
            if (pending) {
                window.clearTimeout(pending.timer);
                delete self._pending[name];
            }
            self._lastDelivered[name] = now;
            self._deliver(name, dropped[name]);
        });
    };

    WsEventSource.prototype.addEventListener = function (name, fn) {
        if (!name || typeof fn !== 'function') return;
        (this._listeners[name] || (this._listeners[name] = [])).push(fn);
    };

    WsEventSource.prototype.removeEventListener = function (name, fn) {
        var list = this._listeners[name];
        if (!list) return;
        var idx = list.indexOf(fn);
        if (idx !== -1) list.splice(idx, 1);
    };

    WsEventSource.prototype.close = function () {
        if (this._closed) return;
        this._closed = true;
        this.readyState = 2;
        document.removeEventListener('visibilitychange', this._onVisibility);
        window.removeEventListener('pageshow', this._onVisibility);
        if (this._pauseTimer) {
            window.clearTimeout(this._pauseTimer);
            this._pauseTimer = null;
        }
        this._paused = false;
        Object.keys(this._pending).forEach(function (name) {
            window.clearTimeout(this._pending[name].timer);
        }, this);
        this._pending = Object.create(null);
        if (this._retryTimer) {
            window.clearTimeout(this._retryTimer);
            this._retryTimer = null;
        }
        var socket = this._socket;
        this._socket = null;
        if (socket) {
            try { socket.close(); } catch (err) { /* already gone */ }
        }
    };

    // sse.js only installs its default when htmx.createEventSource is unset.
    htmx.createEventSource = function (url) { return new WsEventSource(url); };
})();
