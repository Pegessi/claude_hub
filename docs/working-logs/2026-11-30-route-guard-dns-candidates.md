# Route guard DNS candidates (not deployed)

Task `5401621f-b1f2-4381-ab57-8aed47b48696`, reviewed cycle 3. Work remains on
`feat/mac-mini-5401621f`. The live baseline is `83831519`, guard SHA-256
`e818be4a4a2d428f158d15c3f6d8aa89a52faec0cfdc5caa3c73ffc9c7c8ce5f`.
No candidate is installed automatically by Hub or this repository.

## Manual and incident comparison

The owner read the routing/DNS sections of operations manual revision 54 through
lark-doc/shared with the complete response held only in memory. No credentials
were extracted or saved; only section-specific policy was used.

| Manual policy | Current evidence and candidate boundary |
| --- | --- |
| Public IPv4 uses two physical `/1` routes; retain the ZeroTier `/24` | Keep exact prefixes, dynamic physical address and scoped gateway, prior ownership, sentinel veto and actual remote `/24` validation. No default deletion. |
| Remove only Router/ServerAddress from the target service IPv4 | Accept the complete expected service dictionary, target interface and both loopback fields; preserve Addresses/InterfaceName. No Global/Setup/PAC writes. |
| Missing default DNS triggers the existing reactive repair | Candidate A distinguishes default, domain-specific, scoped and service-specific blocks. A reachable/unreachable flag is not authority to change an otherwise present default resolver. |
| Existing ten-second maintenance | Preserve the daemon definition. Actual start times include runtime/throttling; this is not a ten-second recovery guarantee. |
| Historical IP/PID/attribution and recurrence timing | Physical addresses are queried dynamically. Old PIDs, lease addresses and the manual's TapAgent attribution are not new per-event writer proof. Cycle 2 retained the missing setter PID and probe-timeout origin. |
| IPv6 preservation | Existing IPv6 helper is byte-identical; no IPv6 policy change, restart, DHCP action, rank change or new scheduler. |

## Candidate A: proved classifier repair and conservative write core

A default resolver is a complete block in the unscoped section with no domain,
supplemental/scoped flag or mDNS option. Search domains and IPv6 zone syntax are
valid. Unknown/empty/truncated output, stderr, unknown sections and incomplete
service dictionaries close the gate. `default_present` records configuration
presence, not successful system resolution or upstream reachability.

All DNS writes, including retries, require the ownership loaded before this
cycle's auto-adoption, the original physical tuple, exact current `/1` IFA,
sentinel routes, no competing IPv4 VPN/unknown interface/default/gateway route,
and the actual ZeroTier `/24` destination/mask/interface. Immediately repeated
service/safety/default observations must match the original authorization.
Unknown fields/types in the service dictionary are refused conservatively.

Dispatch/result monotonic timestamps bracket the command and postcondition;
`last_dns_repair_at` is sampled after observed repair, not copied from cycle
start. They are not an audited SetValue syscall timestamp. `scutil` has no CAS:
a last-hop/ABA race remains, and a post-write mismatch stops retries without
claiming the attempted write was prevented.

A repairs an independently reproduced detector/gate defect. It is not proof of
the cause of the seven historical DNS/PAC windows and cannot establish ongoing
network stability. The older source fails the domain-only and same-cycle
ownership regression cases; the isolated candidate exercises both positive and
zero-write/refusal paths without querying or mutating the live network.

## Delivery and future deployment

The task evidence directory contains separately hashed source snapshots,
minimal diffs, baseline-failure/new-pass results and independent review:
`~/.claude_hub/dot/artifacts/network-repair-20261127T080853Z/candidate-20261130/`.
No live change is authorized in this cycle. Future commands must back up and
verify the then-current version, install to an exclusive same-directory staging
name and atomically rename. Do not use the old c8f5fb02 backup as a substitute
for the current e818be4a rollback baseline. Concrete commands and stop criteria
are delivered with the candidate artifacts, not run by tests.

Candidate A source SHA-256:
`bada8bc2fd80d78a6f89413ce4d9b93ec6c8c9c19e8760d3821d9fc584d164f3`.
Owner validation: 48 full-script cases plus two namespace cases passed; the old
live baseline failed both primary regression cases as expected. Independent
implementation review passed 22 focused full-script cases plus one namespace
case, with the source hash unchanged. This proves isolated candidate behavior,
not historical attribution, deployment or continued live health.

## Candidate B: separate preventive opt-in

`DNS_PREVENTIVE_STRIP` defaults to `0` before root configuration is read; only
exactly `1` enables the additional timing. With default DNS present, expected
bad fields may then enter A's same write core. Missing DNS remains reactive.
Observe never writes. Separate `dns_preventive_count`, trigger/status and action
logs count completed key strips, not avoided outages or successful healing.
Immediate republication is refused as success; it is not counted as mitigation.

The measurable offline hypothesis is narrow: for an already observed bad
service with default DNS still present, A leaves two fields while B removes them
once, preserving address/interface and remaining idempotent on the next cycle.
A future approved trial would measure primary takeovers per comparable service
republication and total DNS-empty seconds. The seven selected historical
windows total 46.486 seconds, with maximum 9.376 seconds; selected windows are
not an estimated global failure rate or a promised reduction.

B cannot prevent a takeover that happens in the same publication callback,
before its next interval, or in an undetected last-hop/ABA race. It increases
service notifications and read-modify-write competition. Keep it off unless the
additional design decision is approved separately; candidate A alone is the
narrower deliverable. Neither candidate is deployed in this task cycle.

Candidate B source SHA-256:
`3bc6cc2366fa377aa6ef1c6f476edda460e9da1c6def7bbb5bffc5cda2863f5e`.
The final combined suite passed all 60 cases in 227.468 seconds. Independent B
review passed its 10 cases plus environment/config opt-in refusal checks. Two
archived real macOS DNS outputs also passed parser-format checks; this is stored
format evidence, not present or continuous live DNS acceptance.

`verify.sh all` ran: docs/checkout-safety passed; seven application targets could
not run because this worktree lacks backend/frontend dependencies (and has tool
version warnings). This is not an application-suite pass. Deployment/rollback
command blocks are concrete but only syntax-checked, not executed. The live
source/config/plist remain the baseline; natural-cycle and benefit validation
are future approval-gated work.
