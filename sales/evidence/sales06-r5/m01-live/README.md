# M-01 live probe — SUSPENDED inbound failure semantics

R4 verdict residual for M-01: the only open question was the
inbound failure semantics for a SUSPENDED account. SMTP accepts
the message (250), the delivery gate refuses ingest because the
account lacks EmailReceive. Silent discard was REJECTED by the
verdict; RCPT-stage refusal, pre-DATA refusal, or a reliable
post-acceptance DSN were all acceptable closings.

## Method

Fresh candidate-server instance (image
suzumail/stalwart:1.2.0-sales06r3 — the R3-built server binary
carrying the SALES-05/06 enforcement patches), bootstrapped with
the recovery administrator. Two accounts (sender, target) were
provisioned through the genuine sales flow (order → claim →
preset credential → provisioning job). The target was driven to
SUSPENDED by the sales lifecycle (expiry shifted 10 days into the
past, one lifecycle run). Mail was then sent from the LOCAL
sender — so any DSN lands in a mailbox this probe can read — via
(a) the port-25 inbound listener and (b) the submission listener.

Note on listeners: on this bare bootstrap instance the 587
STARTTLS listener does not complete a handshake (default TLS
configuration of a fresh bootstrap; the sales06 test stacks apply
their own settings). The authenticated submission arm therefore
ran over the implicit-TLS submissions listener (465), which is
the same queue entry path. This does not affect the delivery
semantics under test.

## Findings (raw artifacts: probe1.log, probe2.log, dsn-raw.eml)

1. Both arms: SMTP acceptance (sendmail refused = {}).
2. Local delivery then fails at RCPT with 550 5.5.0 "This account
   is not authorized to receive email."
3. The queue generates a standards-shaped DSN to the sender:
   subject "Failed to deliver message", multipart/report with a
   message/delivery-status part (Action: failed, Status: 5.5.0,
   Diagnostic-Code quoting the 550 text) and the original message
   attached. It was delivered to the local sender's inbox in both
   arms.
4. Non-ingestion re-proven in the same run: after a real renewal
   restored the target to ACTIVE, the target inbox was empty —
   neither probe marker was ingested during SUSPENDED.

## Conclusion

The semantics are "accept, then refuse at delivery with a
reliable DSN" — one of the closings the R4 verdict explicitly
accepts. No server change was made for M-01.
