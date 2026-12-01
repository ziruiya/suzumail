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

Certificates: Caddy obtains/renews public certificates for both
hostnames (ACME). Bulwark-to-Stalwart trust inside the internal
network uses the mounted CA (`NODE_EXTRA_CA_CERTS`), independent
of the public edge.

Boundary verification (run at deployment and after any proxy
change; the same probes were used in the dual-host simulation):

1. `curl https://mail.<domain>/jmap/session` -> 401 (auth
   required) — JMAP is reachable.
2. `curl https://webmail.<domain>/` -> 200 — webmail is reachable.
3. `curl https://mail.<domain>:8080/` from a non-localhost source
   -> connection refused — management port is not public.
4. No listener on the host answers management paths via 443:
   the proxy has no route for them; the admin surface answers
   only on 127.0.0.1:8080.
