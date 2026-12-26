export type RequestSession = { isCurrent: () => boolean; csrf?: string };

export function isStaleSession(session: RequestSession | undefined, currentCsrf: string | undefined): boolean {
  return !!session && (!session.isCurrent() || session.csrf !== currentCsrf);
}

// The stream ends silently, as an aborted send does, once the sign-in that
// sent it is no longer selected; later chunks never reach the chat.
export function fenceStreamToIdentity(response: Response, isIdentityCurrent: () => boolean): Response {
  const ended = () => new DOMException("Session ended", "AbortError");
  if (!isIdentityCurrent()) throw ended();
  if (!response.body) return response;
  const fence = new TransformStream<Uint8Array, Uint8Array>({
    flush() {
      if (!isIdentityCurrent()) throw ended();
    },
    transform(chunk, controller) {
      if (!isIdentityCurrent()) throw ended();
      controller.enqueue(chunk);
    },
  });
  return new Response(response.body.pipeThrough(fence), {
    status: response.status,
    statusText: response.statusText,
    headers: response.headers,
  });
}
