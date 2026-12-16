// Headless JSON sends committed blocks. Forward only live assistant text for this invocation.
export function apply(ctx) {
  ctx.on("agent/assistant-stream", ({agent, frame}) => {
    if (frame.type !== "chunk" || frame.chunk.type !== "text-delta" || !frame.chunk.text) return;
    process.stdout.write(JSON.stringify({
      type: "pingpong_delta", sessionId: agent.id, attemptId: frame.attemptId, text: frame.chunk.text
    }) + "\n");
  });
}
