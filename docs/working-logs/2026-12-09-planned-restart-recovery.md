# Recovering work across a planned restart

## Shutdown

The launcher used to give the backend 30 seconds to stop. Active Chat capture
ran after the inbox, subagents, WebSockets and workspace monitor drained. A
single slow drain could consume the remaining time before the backend wrote
any recovery evidence.

The backend now closes native input admission and captures interrupted work
before it waits for producers. Producer shutdown steps have individual
two-second deadlines. Stream teardown has ten seconds to record terminal
events and terminal process cleanup has five seconds. The launcher's final
60-second deadline covers connection draining, lifespan cleanup and lock
release. These in-process deadlines rely on cooperative async cancellation.
The launcher remains responsible for a child that stops responding.

## Verification

The process-level restart test uses a private mailbox, temporary runtime, fake
providers and a dynamically allocated loopback port. One WebSocket shutdown
hook waits indefinitely. It records the durable ticket when its deadline
expires. The replacement resumes the verified conversation once and a second
replacement sends nothing. The test also checks that a turn awaiting approval
receives no input.
