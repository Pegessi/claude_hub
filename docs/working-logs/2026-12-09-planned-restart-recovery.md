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

## Workspace tasks and blind reviews

Capture uses each session's own stream manager. A working task must still own
the same Chat, execution epoch, review cycle and verified provider conversation
at delivery. The replacement sends one continuation with a durable claim.
User stops can revoke the claim. Liveness checks defer to a worker's pending
restart wake. Missing interruption evidence or uncertain delivery leaves the
task available for inspection.

A running blind review records its triggering report, task, epoch, cycle and
attempt in the private restart mailbox before cancellation. Startup consumes
that ticket before it dispatches the reviewer with a fresh restart-specific
call ID. The ordinary verdict path still owns acceptance and rework. Neither a
platform interruption nor a failure to close the old reviewer creates a review
verdict. A crash without a captured restart ticket cannot authorize a retry.

A managed worker may finish its local turn while background child agents
continue. Both task monitoring and worker retirement check the parent tab for
live child turns and pending or queued result notifications. Closing the child
tab does not finish its notification. A terminal inbox receipt releases that
wait once the parent has no other outstanding children or notifications.

Both stream managers start teardown together. A regression test blocks the
managed manager through its shutdown deadline and verifies that the manual
stream still records interruption and cancellation and resumes once. A second
test injects a scheduling error into the first of two blind reviews. The
second review and a manual Chat resume, and a second recovery pass sends
nothing further.
