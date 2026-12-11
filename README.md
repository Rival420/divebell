<p align="center">
  <img src="static/divebell-banner.png"
       alt="Divebell. MCP proxy, enumerate, exploit. Inspect. Intercept. Explore."
       width="100%">
</p>

<p align="center">
  <a href="LICENSE"><img alt="MIT licence" src="https://img.shields.io/badge/licence-MIT-2bf5d8?style=flat-square"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-22d3ee?style=flat-square">
  <img alt="MCP 2024-11-05 to 2026-07-28" src="https://img.shields.io/badge/MCP-2024--11--05%20to%202026--07--28-4c9dff?style=flat-square">
  <img alt="Docker" src="https://img.shields.io/badge/run-docker%20compose-0c3a55?style=flat-square">
</p>

A client-side console for probing JSON-RPC and Model Context Protocol servers.
Point it at an endpoint, hit Descend, and read what comes back. You can then
take any exchange apart, replay it, fuzz it, watch it live, or scan the server
against the requirements in the specification.

> [!IMPORTANT]
> **Divebell originates traffic. It does not yet intercept it.**
>
> Every request comes from Divebell itself. It is a forward proxy in the sense
> that the browser never talks to the target directly. The Flask app does, which
> is how it sidesteps CORS and captures the full wire exchange. It is not an
> intercepting proxy. You cannot point Claude Desktop, Cursor or an agent at
> Divebell and watch that client's real traffic flow through it.
>
> If you are looking for Burp's Proxy tab, it is not here yet. Everything around
> it is: Repeater, Intruder, History with full wire capture, and a conformance
> scanner. See [Not implemented](#not-implemented).

---

## Why

MCP has split into two incompatible eras, and most tooling only speaks one.

Everything from `2024-11-05` through `2025-11-25` is the handshake era. A client
calls `initialize`, the server mints an `Mcp-Session-Id`, and that session
carries protocol version and capability state for every later call.

Revision `2026-07-28` removed all of it. There is no handshake, no session and
no GET stream. Each request declares its own protocol version, client identity
and capabilities in `_meta`, mirrored into `Mcp-Method` and `Mcp-Name` headers
that the server validates against the body.

Divebell speaks both, works out which one a target answers to, and shows you the
exact bytes either way.

## Install

Requires Docker. Nothing else.

```bash
git clone https://github.com/Rival420/divebell.git
cd divebell
docker compose up --build
```

Open http://localhost:5001.

> **Port 5001, not 5000.** macOS binds 5000 to the AirPlay Receiver. Change the
> host side of `ports:` in `compose.yaml` if you prefer another.

> **Targets on your own machine.** Divebell runs inside a container, so
> `localhost` means the container. A server on your host is
> `http://host.docker.internal:PORT/...`.

To run without Docker:

```bash
pip install -r requirements.txt
python app.py          # serves on 127.0.0.1:5001
PORT=5002 python app.py   # another port; HOST=0.0.0.0 to expose it
```

## Quick start

1. Paste an endpoint into the bar at the top, for example
   `http://host.docker.internal:8000/mcp`.
2. Leave the dialect on `auto`.
3. Hit Descend.

Divebell works out which protocol era the server speaks, runs the handshake if
there is one, and enumerates tools, resources, resource templates and prompts,
following `nextCursor` through every page. It then builds a form for each of
them. The era chip shows what it concluded, and hovering it shows why.

`Ctrl`/`Cmd`+`Enter` re-runs Descend, or sends on the Repeater, Intruder and
Stream views.

---

## Views

### Probe

Enumeration, and where you make calls.

**Descend** runs era detection, the handshake, and every listing followed
through its pages. It captures the session id and reuses it.

**Builder** generates a form from what the server published, so you do not have
to hand-write the JSON:

- *tools* becomes `tools/call`, with fields built from each tool's `inputSchema`:
  types, enums, defaults, required markers and descriptions. Tools that publish
  no schema get a raw JSON box instead. Values are typed correctly, so you send
  `{"leaf": 12}` and not `{"leaf": "12"}`. Optional fields left blank are left
  out of the request rather than sent empty, and booleans render as a picker so
  that "false" and "not set" stay distinguishable.
- *resources* becomes `resources/read`, including RFC 6570 URI templates whose
  variables become inputs.
- *prompts* becomes `prompts/get` with its declared arguments.

A panel below the form shows the exact params being sent. **raw editor** and
**repeater** hand the built message off for manual work.

Parameters annotated `x-mcp-header` are mirrored into `Mcp-Param-*` headers in
the modern dialect, base64-wrapped when a value is not header-safe. An
annotation that breaks the constraints in the specification is flagged. A
conformant client would drop the whole tool, but hiding it here would hide
evidence, so Divebell shows it and still lets you fire.

**Quick methods** send one call with whatever headers you paste, including
`server/discover`, which is mandatory from `2026-07-28`. A `-32601` back means
the target is handshake era.

**Raw JSON-RPC** takes an arbitrary method and params, with a notification
toggle.

**claim roots + sampling** is off by default. Divebell cannot answer a
`sampling/createMessage` or `roots/list` request, so advertising those
capabilities will strand any server that takes the offer up. Turn it on when you
want to see what a server does with the claim.

### History

Every exchange Divebell makes, including each pagination round trip, each era
detection probe and each scan request. Request and Response panes each render in
three ways:

- **pretty** for decoded JSON,
- **raw** for the literal HTTP message, request line and headers included,
- **frames** for every SSE frame when a response carried more than one. A tool
  call that reported progress before finishing said more than its final result.

You can copy any request as `curl`, export the log, or send an exchange to the
Repeater or Intruder. The **wire** button on each probe card jumps straight to
it.

### Repeater

Tabbed, editable requests seeded from any exchange: method, URL, headers and
body. The body is sent byte for byte. Malformed JSON is a legitimate thing to
send, and it is how you find out whether a server answers `-32700` or drops the
connection.

Any HTTP method works, not just POST. `GET` reaches the handshake-era listening
stream, `DELETE` terminates a session, and `OPTIONS` often just tells you what
the endpoint accepts. No dialect is applied here, so nothing is added to your
request on the way out.

### Intruder

Wrap any value in `§…§` and fuzz it. **auto-mark** parses the body and marks
every scalar under `params`, leaving numbers unquoted.

- *sniper* fuzzes one position at a time, *battering ram* fuzzes all at once
- payload presets: `0-50`, tool names and resource URIs pulled from your own
  enumeration, traversal strings, and a general fuzz list. You can paste your own
- concurrency, delay, a response grep, and json-escape (on by default, turn it
  off to send quote-breaking payloads)
- results table with status, latency, size, grep hit and an rpc column

The rpc column carries most of the signal. MCP answers `200` for almost
everything, so a protocol error, a tool failure flagged as `result.isError` and
a success all look identical in the HTTP status:

| payload | status | rpc |
|---|---|---|
| *(empty)* | 200 | err -32700 Parse error |
| `1` | 200 | ok |
| `12` | 200 | ok, grep hit |
| `abc` | 200 | err -32700 Parse error |
| `99` | 200 | isError |

### Stream

Watches a channel while it is open. The proxy reports a live request as NDJSON,
one event per line, so a frame appears as soon as it lands upstream instead of
when the response finishes.

Four things it can open:

- **`subscriptions/listen`**, the change stream in the stateless era. Tick the
  notification types you want. The server's acknowledgement says which ones it
  agreed to honour.
- **`GET`**, the standalone listening stream in the handshake era.
- **a `tools/call` watched live**, with *ask for progress*, which adds
  `_meta.progressToken`. A server must not send progress notifications for a
  request that did not ask for them, so the token is the whole opt-in.
- **a custom POST body.**

Keep-alive comments (`:` lines) are shown rather than dropped, because on a quiet
channel they are the only way to tell a live connection from a dead one. The
whole transcript is filed in History as one exchange when the channel closes,
however it closes.

### Auth

Discovery first, credentials afterwards.

**1. Discovery** is entirely unauthenticated. Divebell provokes a challenge,
parses `WWW-Authenticate`, follows `resource_metadata` to the RFC 9728 document,
and follows each authorization server through RFC 8414 and OpenID Connect
Discovery. Well-known URLs are tried in both shapes, since RFC 8414 and RFC 9728
insert the segment between host and path while OIDC appends it.

It reports the chain and what is wrong with it: no protected resource metadata
at all, a `resource` that disagrees with where the document was served, an
issuer that disagrees with the metadata pointing at it, PKCE `S256`
unadvertised, `iss` support unadvertised, plaintext endpoints, or a challenge
with no scope.

**2. Client** takes a pasted `client_id`, an `https://` Client ID Metadata
Document URL, or registers dynamically.

**3. Credential** is where you say what to send and how. Not every MCP server
speaks OAuth, so there are three shapes:

| setting | sends |
|---|---|
| `Authorization: Bearer <value>` | `Authorization: Bearer abc123` |
| a header of your own | `X-Api-Key: abc123`, or any header name you type |
| `Authorization`, written out in full | `Authorization: Token abc123`, `ApiKey abc123`, anything |

Paste a static API key or token here and the rest of the view still works. The
line under the box shows the exact header that will go on the wire, with the
value masked, because guessing wrong about how a credential is carried is the
most common reason a request comes back 401. Anything you typed by hand into the
Headers box takes precedence.

Tick **send this credential on every request** and it rides along on everything:
the handshake, the builder, the Repeater, the Stream view and the Scan.

If your server does use OAuth, **Start PKCE flow** runs the authorization code
flow with PKCE `S256`, the RFC 8707 `resource` parameter, and RFC 9207 `iss`
validation applied as the specification tabulates it. A present `iss` is
compared byte for byte with no normalisation. An absent one is only fatal when
the server advertised support for it. A failed check discards the code instead
of redeeming it. The resulting token lands in the same box and the scheme is set
to Bearer.

**4. Checks** exercises what a server is required to get right, using whichever
scheme you picked:

| check | expected |
|---|---|
| no credential at all | refused |
| the credential you supplied | accepted |
| the same credential with a character appended | refused |
| a credential that was never issued | refused |
| a credential issued for a different server | refused |
| the credential in the query string | refused |

The cross-server check is the important one. A server MUST validate that a
credential was issued for it, and accepting somebody else's is the
confused-deputy failure that the resource indicator requirement exists to
prevent. The query-string check is opt-in and asks first, because it writes a
real credential into the target's access logs.

### Scan

Enumerates a target, then reports what is wrong with what came back. The scan
enumerates the target itself rather than trusting whatever is already on screen,
so every conclusion has a request behind it in the same run. Each finding keeps
a handle on the requests that produced it, one click from the report into
History.

Passive checks send nothing beyond the enumeration and always run:

| id | looks for |
|---|---|
| `schema.network-ref` | a `$ref` pointing at a URL. A client that resolved it would issue a request of the server's choosing from inside its own network |
| `schema.header-leak` | `x-mcp-header` on a password, token or key shaped parameter, where every proxy on the path can read it |
| `schema.header-unreachable` | an annotation a conformant client would reject the whole tool over |
| `schema.unbounded` | schema depth and subschema count high enough to make validation a denial-of-service vector |
| `schema.missing`, `schema.invalid` | no `inputSchema`, or one that is not a JSON Schema object |
| `naming.collision`, `naming.charset` | duplicate or awkward tool names |
| `capability.absent` | a capability advertised whose method does not answer |
| `capability.undeclared` | a method that answers without its capability being declared |
| `content.surface` | how much server-controlled text reaches the model |
| `content.steering` | text addressed to the model rather than the reader: personas, "ignore previous", "do not tell the user", chat-role markers. Quoted as data, never acted on |

Active probes are individually selectable, and skipped probes say why. A check
that silently did not run reads the same as a check that passed.

| id | question |
|---|---|
| `origin` | does a foreign `Origin` get served? Servers MUST validate it and answer 403. This is the DNS-rebinding defence, and it matters most for locally bound servers |
| `version` | does the server reject a revision it cannot speak, or silently answer something else? Does it require `MCP-Protocol-Version` at all? |
| `headers` | modern era only. Can `Mcp-Method` disagree with the body? If a gateway routes on the header while the server executes the body, the two can be pointed at different methods |
| `session` | handshake era only. Is a fabricated session id accepted, and does the real one look guessable? Only runs when the server actually issues one |
| `unauth` | with the credential removed, what still answers? Takes off the header you configured as well as the usual suspects |

Findings cite the requirement they rest on. **Copy as markdown** produces a
report you can paste into a ticket.

---

## Protocol coverage

| | handshake era<br>`2024-11-05` to `2025-11-25` | stateless era<br>`2026-07-28` |
|---|---|---|
| opening | `initialize`, then `notifications/initialized` | none, or `server/discover` |
| state | `Mcp-Session-Id` header | per-request `_meta` |
| version | `MCP-Protocol-Version` header, from `2025-06-18` | header and `_meta`, validated against each other |
| mirrored headers | none | `Mcp-Method`, `Mcp-Name`, `Mcp-Param-*` |
| enumeration | `tools`, `resources`, `resources/templates`, `prompts`, all paginated | the same, plus `server/discover` |
| invocation | `tools/call`, `resources/read`, `prompts/get` | the same |
| streams | `GET` listening stream | `subscriptions/listen` |
| teardown | `DELETE` | none |
| errors named | `-32700` to `-32603`, and `-32002` | plus `-32020`, `-32021`, `-32022` |

Era detection follows the ladder the specification lays out for dual-era
clients. It sends a modern request first, and on failure inspects the body. A
specification-reserved error (`-32020`, `-32021`, `-32022`) proves the server is
modern even though that request failed, so Divebell corrects and retries instead
of falling back. On `-32022` it reads `data.supported` and offers the versions
the server admits to. Anything else drops to `initialize`, and failing that to a
`GET` looking for the `endpoint` event of the deprecated 2024-11-05 transport.

Every rung is a real request, so all of them appear in History.

## Responsible use

Divebell sends deliberately malformed frames, forged session identifiers,
foreign `Origin` headers and fuzzing payloads. Point it only at servers you own
or are authorized to test. The active probes in the Scan view and the token
checks in the Auth view are the ones to be careful with. Passive checks send
nothing beyond a normal enumeration.

The query-string token check writes a real credential into the target's access
logs, so it is off by default and asks before running.

Divebell displays a server's `instructions` field, tool descriptions and
resource contents as data. That text is attacker-controlled if the server is,
which is why the Scan view inventories it.

## Credential handling

A credential held in the Auth view lives in one browser tab, in memory. It is
not written to `localStorage` and never reaches the proxy's storage. It is
stripped from anything that leaves the page: history exports and copy-as-curl
replace `Authorization`, `Cookie`, `X-Api-Key` and whatever header name you
chose with `[redacted by Divebell]`. Reloading the page loses it, which is a
reasonable trade for a credential you did not have to store.

The PKCE code verifier is minted per flow, stays in the tab, and the proxy keeps
no record of it.

## Configuration

Constants at the top of `app.py`:

| | default | |
|---|---|---|
| `MODERN_VERSIONS`, `LEGACY_VERSIONS` | | the revisions offered in the dialect picker |
| `PROTOCOL_VERSION` | `2025-06-18` | the default dialect |
| `DEFAULT_TIMEOUT`, `MAX_TIMEOUT` | 30 s, 120 s | per request |
| `STREAM_SECONDS` | 10 s | how long a buffered read will sit on an open stream |
| `LIVE_SECONDS`, `LIVE_SLOTS` | 900 s, 4 | ceiling and concurrency for the Stream view |
| `MAX_BODY_BYTES` | 4 MB | response size cap |
| `MAX_PAGES` | 25 | stops following a `nextCursor` that never ends |

## Architecture

The browser never talks to the target. Every request Divebell makes is forwarded
through a small Flask app, which sidesteps CORS, negotiates both
`application/json` and `text/event-stream`, and records the full wire exchange
in both directions. "Proxy" here means forwarding on Divebell's own behalf,
rather than standing in the path of another client's traffic.

```
app.py                     exchange() -> Dialect -> Conversation -> the routes
checks.py                  passive analysis: pure functions over an enumeration
                             result. Nothing in this file sends a byte
templates/index.html       markup
templates/callback.html    the OAuth redirect target
static/divebell.css        styles
static/divebell.js         probe, builder, history, repeater, intruder,
                             stream, auth, scan
static/divebell-icon.png   square mark, used as favicon, touch icon and header
static/divebell-logo.png   logo with wordmark
static/divebell-banner.png banner for this README and the repo social preview
```

Three layers, each with one job:

- `exchange()` moves bytes and records both halves. It is the only place that
  touches a socket.
- `Dialect` shapes a request for one protocol era: whether a handshake happens,
  whether a session is carried, what decorates the params, and which headers
  mirror the body. The era differences live here and nowhere else.
- `Conversation` holds whatever state the era needs. That is a session id for
  the handshake era, and nothing at all for the stateless one.

### HTTP API

Every view is a thin client over these:

| endpoint | |
|---|---|
| `POST /api/detect` | run the era-detection ladder and return the trail |
| `POST /api/probe` | full enumeration in whichever era the target speaks |
| `POST /api/rpc` | one JSON-RPC call in a chosen or detected dialect |
| `POST /api/replay` | one request, verbatim body, any HTTP method |
| `POST /api/stream` | open a request and report it live as NDJSON |
| `POST /api/scan` | enumerate and report findings |
| `POST /api/auth/discover` | the unauthenticated discovery chain |
| `POST /api/auth/pkce` | mint verifier, challenge and state |
| `POST /api/auth/register` | dynamic client registration |
| `POST /api/auth/token` | redeem a code or refresh, with `iss` validation |
| `POST /api/auth/checks` | the authorization behaviour checks |
| `GET /callback` | OAuth redirect target, hands the code to the opener |

## Notes

- **Redirects are reported, not followed.** A console that quietly chases a 302
  hides the hop, and the hop is often the interesting part: an http to https
  upgrade, a path rewrite, or an OAuth callback carrying a code.
- **Live streams are read a line at a time.** Reading by chunk size waits for
  that many bytes before returning anything, which holds every frame until the
  stream closes. Streaming requests also ask for `Accept-Encoding: identity`,
  since compression makes a frame wait for a block boundary.
- **Listing pagination stops after 25 pages** and says so, instead of following
  a hostile cursor forever.
- Operator-supplied headers win over every default, including
  `MCP-Protocol-Version`, so any of them can be overridden or tested by leaving
  them out.

## Not implemented

Listed here because a probe that quietly skips things is harder to trust than
one that does less and says so.

- **An intercepting proxy.** The biggest gap. Divebell cannot yet sit between a
  real MCP client and a server, capture what passes, hold a request while you
  edit it, and forward it on. Most of the pieces are here already: full wire
  capture, a history, a repeater that sends verbatim bodies, and dialect-aware
  request building. The listener is not. Building it properly means an HTTP
  endpoint that accepts an arbitrary MCP client's requests, an interception queue
  with forward, drop and edit, upstream forwarding that preserves the session or
  `_meta` the client established, streaming passthrough so SSE responses are
  relayed frame by frame instead of buffered, and CA-signed TLS interception for
  HTTPS targets. For stdio-based clients it also means a shim binary the client
  launches instead of the real server.
- **stdio transport.** Divebell is HTTP only. A large share of MCP servers are
  subprocesses speaking newline-delimited JSON-RPC.
- **`completion/complete`**, `logging/setLevel`, and the `_meta` log-level field.
- **Multi Round-Trip Requests.** A `resultType: "input_required"` is displayed,
  but the `inputResponses` retry is not driven.
- **`outputSchema` validation.** A tool's declared output schema is shown, but
  structured results are not validated against it.
- **Tool annotations** are not surfaced in the builder, so the Intruder will fuzz
  a tool annotated as destructive without warning you.
- **Extensions** such as Tasks, MCP Apps and Skills are neither advertised nor
  reported.

## Licence

MIT. See [LICENSE](LICENSE).
