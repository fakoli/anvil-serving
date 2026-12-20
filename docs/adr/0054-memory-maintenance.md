# ADR-0054 — Protect memory writes during primary inference maintenance

- **Status** Proposed
- **Date** 2026-12-20
- **Relates to** ADR-0033, ADR-0046, [memory operations](../HINDSIGHT.md#uncertain-router-receipts)

## Context

Hindsight can accept a retain and then require inference to extract facts.
If a benchmark pauses the extraction tier between those steps, an uncertain
write can place the bank on hold. A client cannot infer from a failed response
whether the bank changed. Retrying risks duplicates.

## Considered options

Refusing every retain during maintenance makes each client responsible for
recovery. An in-memory queue loses acknowledged receipts at restart. A durable
queue adds sensitive local storage and an operator recovery obligation.

## Decision

Protect synchronous retains in the managed POSIX router at the shared REST
and MCP boundary. The deployment contract assumes extraction uses the
declared `llm.primary` alias. A primary pause or route hold stops new sends
and waits up to two seconds for active sends before changing admission.
Benchmarks and swaps must use that barrier and drain. Direct backend stops
and clients that bypass this router are outside its protection.

Store a versioned, bounded intent in private SQLite under a dedicated
directory on persistent storage. Return a receipt only after commit. A
receipt records local custody. The original request has no upstream dispatch.
Recheck primary identity, admission and the original authority and destination
before delivery. There is no alternate model selection.

- A queued intent starts pending. Claiming it commits sending before dispatch.
- Only a proven temporary failure before transport can return it to pending.
  A definitive denial removes the content and retains a bounded rejection
  receipt. An exact synchronous acknowledgement removes the row.
- A crash after claim or uncertain transport leaves the row sending and
  fences later entries for the same bank. Other banks can progress.
- A local owner may settle a stranded receipt after inspecting native
  evidence. Delivery and settlement share an exclusive lock. The owner
  attests the meaning of the evidence. The CLI checks the exact file digests,
  receipt, bank and intent binding and requires confirmation. It cannot
  resubmit the retain or clear a Hindsight hold.

## Consequences

Protect the volume and its backups as private memory content. Monitor the
aggregate queue and treat capacity exhaustion as a refusal. Preserve the
database during rollback. A predecessor without queue support cannot drain
it. Keep memory ingress closed if older code could overtake pending writes.
Restore a compatible reader and reconcile uncertainty before resuming.
The initial schema is for new installations. Future incompatible changes
require explicit migration and recovery tests. Never reinterpret an old
intent as permission for a different request.
