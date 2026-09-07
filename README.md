<p align="center">
  <img src="static/divebell-banner.png"
       alt="Divebell — MCP proxy, enumerate, exploit. Inspect. Intercept. Explore."
       width="100%">
</p>

<p align="center">
  <a href="LICENSE"><img alt="MIT licence" src="https://img.shields.io/badge/licence-MIT-2bf5d8?style=flat-square"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-22d3ee?style=flat-square">
  <img alt="MCP 2024-11-05 to 2026-07-28" src="https://img.shields.io/badge/MCP-2024--11--05%20%E2%86%92%202026--07--28-4c9dff?style=flat-square">
  <img alt="Docker" src="https://img.shields.io/badge/run-docker%20compose-0c3a55?style=flat-square">
</p>

**A client-side console for probing JSON-RPC and Model Context Protocol servers.**
Point it at an endpoint, hit **Descend**, and read what surfaces — then take any
exchange apart, replay it, fuzz it, watch it live, or scan the server for the
things the specification says it must get right.

> [!IMPORTANT]
> **Divebell originates traffic; it does not yet intercept it.**
>
> Every request comes from Divebell itself. It is a *forward* proxy in the sense
> that the browser never talks to the target directly — the Flask app does, which
> is how it sidesteps CORS and captures the full wire exchange. It is **not** an
> intercepting proxy: you cannot point Claude Desktop, Cursor or an agent at
> Divebell and watch that client's real traffic flow through it.
>
> If you are looking for Burp's *Proxy* tab, it is not here yet. Everything
> around it — Repeater, Intruder, History with full wire capture, and a
> conformance scanner — is. See [Not implemented](#not-implemented).

---

## Why

MCP has split into two incompatible eras, and most tooling only speaks one.

Everything from `2024-11-05` through `2025-11-25` is **handshake-era**: a client
calls `initialize`, the server mints an `Mcp-Session-Id`, and that session
carries protocol version and capability state for every later call.

Revision `2026-07-28` deleted all of it. There is no handshake, no session and no
GET stream. Each request instead declares its own protocol version, client
identity and capabilities in `_meta`, mirrored into `Mcp-Method` / `Mcp-Name`
headers that the server validates against the body.

Divebell speaks both, works out which one a target answers to, and shows you the
exact bytes either way.

## Install

Requires Docker. Nothing else.

```bash
git clone https://github.com/Rival420/divebell.git
cd divebell
docker compose up --build
```

Open **http://localhost:5001**.

> **Port 5001, not 5000** — macOS binds 5000 to the AirPlay Receiver. Change the
> host side of `ports:` in `compose.yaml` if you prefer another.

> **Targets on your own machine** — Divebell runs *inside* a container, so
> `localhost` means the container. A server on your host is
> `http://host.docker.internal:PORT/...`.

To run without Docker:

```bash
pip install -r requirements.txt
python app.py          # serves on :5000
```

## Quick start

1. Paste an endpoint into the bar at the top, e.g. `http://host.docker.internal:8000/mcp`.
2. Leave **dialect** on `auto · detect`.
3. Hit **Descend ▸ enumerate**.

Divebell works out which protocol era the server speaks, runs the full
handshake if there is one, enumerates tools, resources, resource templates and
prompts — following `nextCursor` through every page — and builds a form for
each of them. The **era** chip tells you what it concluded and hovering it shows
why.

`Ctrl`/`Cmd`+`Enter` re-runs Descend, or sends on the Repeater, Intruder and
Stream views.

---

## Views

### Probe

The enumeration view, and where you make calls.

- **Descend ▸ enumerate** — era detection, handshake, and every listing followed
  through its pages. Captures the session id and reuses it.
- **Builder** — generates a form from what the server published, so you never
  hand-write the JSON:
  - *tools* → `tools/call`, fields built from each tool's `inputSchema`: types,
    enums, defaults, `required` markers, descriptions, and a raw JSON box when a
    tool publishes no schema. Values are properly typed — `{"leaf": 12}`, not
    `{"leaf": "12"}`. Optional fields left blank are omitted rather than sent
    empty, and booleans render as a picker so "false" and "not set" stay
    distinguishable.
  - *resources* → `resources/read`, including RFC 6570 URI templates whose
    variables become inputs.
  - *prompts* → `prompts/get` with its declared arguments.

  A live panel shows the exact params being sent. **→ raw editor** and
  **→ repeater** hand the built message off for manual work.

  Parameters annotated `x-mcp-header` are mirrored into `Mcp-Param-*` headers in
  the modern dialect, base64-wrapped when a value is not header-safe. An
  annotation that breaks the spec's constraints is flagged — a conformant client
  would drop the whole tool, but a probe that hid it would be hiding evidence.
- **Quick methods** — one call with whatever headers you paste, including
  `server/discover` (mandatory since `2026-07-28`; a `-32601` back means the
  target is handshake-era).
- **Raw JSON-RPC** — arbitrary method and params, with a notification toggle.
- **claim roots + sampling** — off by default. Divebell cannot answer a
  `sampling/createMessage` or `roots/list` request, so advertising those
  capabilities strands any server that takes the offer up. Turn it on
  deliberately to see what a server does with the claim.

### History

Every exchange Divebell makes — including each pagination round trip, each era
detection probe and each scan request — with **Request | Response** panes in:

- **pretty** — decoded JSON,
- **raw** — the literal HTTP message, request line and headers included,
- **frames** — every SSE frame when a response carried more than one. A tool
  call that reported progress before finishing said more than its result.

Copy any request as `curl`, export the log, or send an exchange to the Repeater
or Intruder. The **wire ▸** button on each probe card jumps straight to it.

### Repeater

Tabbed, editable requests seeded from any exchange — method, URL, headers and
body — with the body sent **verbatim**. Malformed JSON is a legitimate thing to
send; it is how you find out whether a server answers `-32700` or drops the
connection.

Any HTTP method, not just POST: `GET` reaches the handshake-era listening
stream, `DELETE` terminates a session, `OPTIONS` often just tells you what the
endpoint accepts. No dialect is applied here — verbatim means verbatim.

### Intruder

Wrap any value in `§…§` and fuzz it. **auto-mark §values§** parses the body and
marks every scalar under `params`, correctly leaving numbers unquoted.

- *sniper* (one position at a time) and *battering ram* (all positions at once)
- payload presets: `0–50`, tool names and resource URIs pulled from your own
  enumeration, traversal strings, a general fuzz list — or paste your own
- concurrency, delay, a response **grep**, and **json-escape** (on by default;
  turn it off to send quote-breaking payloads)
- results table with status, latency, size, grep hit, and an **rpc** column

That last column is the one that matters. MCP answers `200` for almost
everything, so the interesting distinction — protocol error, versus a tool
failure flagged as `result.isError`, versus success — is invisible in the HTTP
status alone:

| payload | status | rpc |
|---|---|---|
| *(empty)* | 200 | err −32700 Parse error |
| `1` | 200 | ok |
| `12` | 200 | ok ✓ *(grep hit)* |
| `abc` | 200 | err −32700 Parse error |
| `99` | 200 | isError |

### Stream

Watching a channel while it is open. The proxy reports a live request as NDJSON,
one event per line, so a frame appears the moment it lands upstream rather than
when the response finishes.

- **`subscriptions/listen`** — the stateless era's change stream. Tick the
  notification types you want; the server's acknowledgement says which it agreed
  to honour.
- **`GET`** — the handshake-era standalone listening stream.
- **a `tools/call`, watched live** — with *ask for progress*, which adds
  `_meta.progressToken`. A server **must not** send progress notifications for a
  request that did not ask, so the token is the entire opt-in.
- **a custom POST body.**

Keep-alive comments (`:` lines) are surfaced rather than swallowed — on a quiet
channel they are how you tell live from dead. The whole transcript is filed in
History as one exchange when the channel closes, however it closes.

### Auth

Reconnaissance first, credentials second.

**1 · Discovery** is entirely unauthenticated. Divebell provokes a challenge,
parses `WWW-Authenticate`, follows `resource_metadata` to the RFC 9728 document,
and follows each authorization server through RFC 8414 and OpenID Connect
Discovery — trying well-known URLs in both shapes, since RFC 8414/9728 *insert*
the segment between host and path while OIDC *appends* it.

It reports the chain and what is wrong with it: no protected resource metadata
at all, a `resource` that disagrees with where the document was served, an
issuer that disagrees with the metadata pointing at it, PKCE `S256`
unadvertised, `iss` support unadvertised, plaintext endpoints, a challenge with
no scope.

**2 · Client** takes a pasted `client_id`, an `https://` Client ID Metadata
Document URL, or registers dynamically.

**3 · Authorize** runs the authorization code flow with PKCE `S256`, the
RFC 8707 `resource` parameter, and RFC 9207 `iss` validation applied exactly as
the specification tabulates it — a present `iss` is compared byte-for-byte with
no normalisation; an absent one is fatal only when the server advertised it. A
failed check discards the code rather than redeeming it.

**4 · Checks** exercises what a server is required to get right:

| check | expected |
|---|---|
| no credential at all | refused |
| the token you supplied | accepted |
| a token with its signature mangled | refused |
| a bare garbage token | refused |
| a token minted for a different audience | **refused** |
| token in the query string | refused |

The audience check is the important one: a server MUST validate that a token was
issued for *it*, and accepting somebody else's is the confused-deputy failure
the resource-indicator requirement exists to prevent. The query-string check is
opt-in and asks first, because it writes a real credential into the target's
access logs.

### Scan

Enumerate a target, then say what is wrong with what came back. The scan
enumerates the target itself rather than trusting whatever is already on screen,
so every conclusion has a request behind it **in the same run** — and every
finding keeps a handle on the requests that produced it, one click from the
report into History.

**Passive checks** cost nothing and always run:

| id | looks for |
|---|---|
| `schema.network-ref` | a `$ref` pointing at a URL — a client that resolved it would issue a request of the server's choosing from inside its own network |
| `schema.header-leak` | `x-mcp-header` on a password/token/key-shaped parameter, where every proxy on the path can read it |
| `schema.header-unreachable` | an annotation a conformant client would reject the whole tool over |
| `schema.unbounded` | schema depth and subschema count that make validation a denial-of-service vector |
| `schema.missing`, `schema.invalid` | no `inputSchema`, or one that is not a JSON Schema object |
| `naming.collision`, `naming.charset` | duplicate or awkward tool names |
| `capability.absent` | a capability advertised whose method does not answer |
| `capability.undeclared` | a method that answers without its capability being declared |
| `content.surface` | how much server-controlled text reaches the model |
| `content.steering` | text addressed to the *model* rather than the reader — personas, "ignore previous", "do not tell the user", chat-role markers. Quoted as data, never followed |

**Active probes** are individually selectable, and skipped probes say why —
a check that silently did not run reads exactly like a check that passed:

| id | question |
|---|---|
| `origin` | does a foreign `Origin` get served? Servers MUST validate it and answer 403. This is the DNS-rebinding defence, and it matters most for locally bound servers |
| `version` | does the server reject a revision it cannot speak, or silently answer something else? Does it require `MCP-Protocol-Version` at all? |
| `headers` | *(modern)* can `Mcp-Method` disagree with the body? If a gateway routes on the header while the server executes the body, they can be pointed at different methods |
| `session` | *(legacy)* is a fabricated session id accepted, and does the real one look guessable? Only runs when the server actually issues one |
| `unauth` | with the credential removed, what still answers? |

Findings cite the requirement they rest on. **Copy as markdown** produces a
report you can paste into a ticket.

---

## Protocol coverage

| | handshake era<br>`2024-11-05` … `2025-11-25` | stateless era<br>`2026-07-28` |
|---|---|---|
| opening | `initialize` → `notifications/initialized` | none; `server/discover` |
| state | `Mcp-Session-Id` header | per-request `_meta` |
| version | `MCP-Protocol-Version` header *(from `2025-06-18`)* | header **and** `_meta`, validated against each other |
| mirrored headers | — | `Mcp-Method`, `Mcp-Name`, `Mcp-Param-*` |
| enumeration | `tools`, `resources`, `resources/templates`, `prompts`, all paginated | same, plus `server/discover` |
| invocation | `tools/call`, `resources/read`, `prompts/get` | same |
| streams | `GET` listening stream | `subscriptions/listen` |
| teardown | `DELETE` | — |
| errors named | `-32700` … `-32603`, `-32002` | plus `-32020`, `-32021`, `-32022` |

Era detection follows the ladder the specification lays out for dual-era
clients: a modern request first, and on failure inspect the body — a
specification-reserved error (`-32020`, `-32021`, `-32022`) proves the server is
modern even though that request failed, so correct and retry rather than falling
back; on `-32022` Divebell reads `data.supported` and offers the versions the
server admits to. Anything else drops to `initialize`, and failing that to a
`GET` looking for the deprecated 2024-11-05 transport's `endpoint` event.

Every rung is a real request, so all of them appear in History.

## Responsible use

Divebell sends deliberately malformed frames, forged session identifiers,
foreign `Origin` headers and fuzzing payloads. **Point it only at servers you
own or are authorized to test.** The active probes in the Scan view and the
token checks in the Auth view are the ones to be careful with; passive checks
send nothing beyond a normal enumeration.

The query-string token check writes a real credential into the target's access
logs, so it is off by default and asks before running.

Divebell displays a server's `instructions` field, tool descriptions and
resource contents as **data**. That text is attacker-controlled if the server
is, and the Scan view inventories it for exactly that reason.

## Credential handling

An access token obtained through the Auth view lives in one browser tab, in
memory. It is not written to `localStorage`, never reaches the proxy's storage,
and is stripped from anything that leaves the page — history exports and *copy
as curl* replace `Authorization`, `Cookie` and `X-Api-Key` with
`[redacted by Divebell]`. Reloading the page loses the token, which is the right
trade for a credential you did not have to store.

The PKCE code verifier is minted per flow, stays in the tab, and the proxy keeps
no record of it.

## Configuration

Constants at the top of `app.py`:

| | default | |
|---|---|---|
| `MODERN_VERSIONS`, `LEGACY_VERSIONS` | — | the revisions offered in the dialect picker |
| `PROTOCOL_VERSION` | `2025-06-18` | the default dialect |
| `DEFAULT_TIMEOUT` / `MAX_TIMEOUT` | 30 s / 120 s | per-request |
| `STREAM_SECONDS` | 10 s | how long a *buffered* read will sit on an open stream |
| `LIVE_SECONDS` / `LIVE_SLOTS` | 900 s / 4 | ceiling and concurrency for the Stream view |
| `MAX_BODY_BYTES` | 4 MB | response size cap |
| `MAX_PAGES` | 25 | stops following a `nextCursor` that never ends |

## Architecture

The browser never talks to the target. Every request Divebell makes is forwarded
through a small Flask app, which sidesteps CORS, negotiates both
`application/json` and `text/event-stream`, and records the full wire exchange in
both directions. "Proxy" here means *forwarding on Divebell's own behalf* — not
standing in the path of another client's traffic.

```
app.py                     exchange() → Dialect → Conversation → the routes
checks.py                  passive analysis: pure functions over an enumeration
                             result. Nothing in this file sends a byte
templates/index.html       markup
templates/callback.html    the OAuth redirect target
static/divebell.css        styles
static/divebell.js         probe, builder, history, repeater, intruder,
                             stream, auth, scan
static/divebell-icon.png   square mark — favicon, touch icon, header
static/divebell-logo.png   logo with wordmark
static/divebell-banner.png banner — this README, and the repo social preview
```

Three layers, each with one job:

- **`exchange()`** moves bytes and records both halves. It is the only place
  that touches a socket.
- **`Dialect`** shapes a request for one protocol era — whether a handshake
  happens, whether a session is carried, what decorates the params, which
  headers mirror the body. The era differences live here and nowhere else.
- **`Conversation`** holds whatever state the era needs: a session id for the
  handshake era, nothing at all for the stateless one.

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
| `GET /callback` | OAuth redirect target; hands the code to the opener |

## Notes

- **Redirects are reported, not followed.** A console that quietly chases a 302
  hides the hop, and the hop is often the interesting part — an http→https
  upgrade, a path rewrite, an OAuth callback carrying a code.
- **Live streams are read a line at a time.** Reading by chunk size waits for
  that many bytes before returning anything, which holds every frame until the
  stream closes. Streaming requests also ask for `Accept-Encoding: identity`,
  since compression makes a frame wait for a block boundary.
- **Listing pagination stops after 25 pages** and says so, rather than following
  a hostile cursor forever.
- Operator-supplied headers win over every default, including
  `MCP-Protocol-Version`, so any of them can be overridden or tested by
  omission.

## Not implemented

Stated plainly, because a probe that quietly skips things is worse than one that
does less:

- **An intercepting proxy.** The headline gap. Divebell cannot yet sit between a
  real MCP client and a server, capture what passes, hold a request while you
  edit it, and forward it on. The pieces are mostly here — full wire capture, a
  history, a repeater that sends verbatim bodies, dialect-aware request building
  — but the listener is not. Doing it properly means an HTTP endpoint that
  accepts an arbitrary MCP client's requests, an interception queue with
  forward/drop/edit, upstream forwarding that preserves the session or `_meta`
  the client established, streaming passthrough so SSE responses are relayed
  frame by frame rather than buffered, and CA-signed TLS interception for HTTPS
  targets. For stdio-based clients it also means a shim binary the client
  launches instead of the real server.
- **stdio transport.** Divebell is HTTP-only; a large share of MCP servers are
  subprocesses speaking newline-delimited JSON-RPC.
- **`completion/complete`**, `logging/setLevel`, and the `_meta` log-level field.
- **Multi Round-Trip Requests.** A `resultType: "input_required"` is displayed,
  but the `inputResponses` retry is not driven.
- **`outputSchema` validation.** A tool's declared output schema is shown but
  structured results are not validated against it.
- **Tool `annotations`** are not surfaced in the builder, so the Intruder will
  fuzz a tool annotated as destructive without warning you.
- **Extensions** — Tasks, MCP Apps, Skills — are neither advertised nor reported.

## Licence

MIT. See [LICENSE](LICENSE).
