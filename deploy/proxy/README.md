# HTTPS entry & management boundary

The proxy (Caddy) is the single owner of host port 443 on the
mail host. Routes:

| Hostname | Upstream | Surface |
|---|---|---|
| `mail.<domain>` | stalwart:443 (internal) | JMAP, DAV — user surface, Stalwart auth |
| `webmail.<domain>` | bulwark:3000 (internal) | Webmail UI — Bulwark/Stalwart auth |

Not routed, by construction (no handler exists):

- the management UI and management API — Stalwart's management
  HTTP listener (8080) is published on `127.0.0.1` only and is
  reached through an SSH tunnel;
- any path on the webmail hostname other than Bulwark itself.

On top of "no route", the mail hostname refuses the
management-surface path prefixes AT THE EDGE (defense in
depth, enforced by the Caddyfile's `@mgmt` matcher, not by
comment): `/admin`, `/management`, `/api/admin` and everything
under them get a 404 answered by the proxy itself, so they
never reach Stalwart whatever its listeners serve.

Upstream TLS: the proxy verifies Stalwart's certificate —
chain to a trusted root AND name match against the mail
hostname (`tls_server_name` sets the SNI and the verification
name; the container's service name would fail). There is no
`tls_insecure_skip_verify` anywhere. Probe 5 below proves
verification is live: a wrong verification name yields 502.

Certificates: Caddy obtains/renews public certificates for both
hostnames (ACME). Bulwark-to-Stalwart trust inside the internal
network uses the mounted CA (`NODE_EXTRA_CA_CERTS`), independent
of the public edge.

Boundary verification (run at deployment and after any proxy
change; the same probes were used in the dual-host simulation):

1. `curl https://mail.<domain>/jmap/session` -> a response FROM
   Stalwart (401, or the session document — never the proxy's
   own 404) — JMAP is reachable through the edge.
2. `curl https://webmail.<domain>/` -> 200 — webmail is reachable.
3. `curl https://mail.<domain>:8080/` from a non-localhost source
   -> connection refused — management port is not public.
4. `curl https://mail.<domain>/admin` (and `/management`,
   `/api/admin/...`) -> 404 with the proxy's own signature
   (`Server: Caddy`, empty body) — refused at the edge, never
   proxied.
5. Upstream verification: temporarily set a wrong
   `tls_server_name` in a scratch copy of the Caddyfile ->
   proxied requests fail 502; restore the correct name -> 200.
