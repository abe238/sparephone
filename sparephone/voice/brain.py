"""Language-model adapters. The session sees only Brain / BrainStream (interfaces.py).

The model's one power is to end the call. ClaudeBrain exposes it as a tool with no inputs; the local
adapter reads a final <END_CALL> marker. Either way the adapter only emits an "end_call" event: it never
runs anything. Credentials come from the environment (ANTHROPIC_API_KEY), never from a file in this repo.
"""
import json
import queue
import re
import threading
import urllib.error
import urllib.request

from .interfaces import BrainEvent
from .tts import _endpoint

END_CALL_TOOL = {
    "name": "end_call",
    "description": "End the phone call. Use it right after a short goodbye, when the conversation is over, "
                   "the caller asks to stop, or the caller objects to the call.",
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}
MARKER = "<END_CALL>"


class ThreadedBrainStream:
    """Runs `run(cancelled)` (a generator of BrainEvent that may block on the network) on a worker thread."""

    def __init__(self, run):
        self._q = queue.Queue()
        self._cancelled = threading.Event()
        self.error = None                   # the exception behind a "failed" event, for the self check's fixed wording; never printed
        threading.Thread(target=self._pump, args=(run,), daemon=True).start()

    def _pump(self, run):
        try:
            for ev in run(self._cancelled):
                if self._cancelled.is_set():
                    return
                self._q.put(ev)
        except Exception as e:
            if not self._cancelled.is_set():
                self.error = e
                self._q.put(BrainEvent("failed"))

    def poll(self):
        out = []
        while True:
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                return out

    def cancel(self):
        self._cancelled.set()


class ClaudeBrain:
    """Claude through the official SDK (`pip install anthropic`), streamed so the first sentence is spoken
    while the rest is still being written. Prompt caching is on for the fixed instructions (below the
    model's minimum cacheable size it does nothing). Effort is low: a spoken turn is short and latency
    matters more than depth. The default model defaults to a Sonnet model; any model id works."""

    def __init__(self, model="claude-sonnet-5-5", effort="low", client=None, max_tokens=2000):
        if client is None:
            import anthropic
            client = anthropic.Anthropic()          # ANTHROPIC_API_KEY from the environment
        self.client, self.model, self.effort, self.max_tokens = client, model, effort, max_tokens

    def start(self, system, messages):
        return ThreadedBrainStream(lambda cancelled: self._run(system, messages, cancelled))

    def _run(self, system, messages, cancelled):
        with self.client.messages.stream(
                model=self.model, max_tokens=self.max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=messages, tools=[END_CALL_TOOL], output_config={"effort": self.effort}) as stream:
            for text in stream.text_stream:
                if cancelled.is_set():
                    return
                yield BrainEvent("text", text)
            final = stream.get_final_message()
        if final.stop_reason == "refusal":
            yield BrainEvent("failed")
            return
        if any(b.type == "tool_use" and b.name == END_CALL_TOOL["name"] for b in final.content):
            yield BrainEvent("end_call")
        yield BrainEvent("done")


class LocalReplyFilter:
    """Cleans a local model's stream: drops <think> blocks and the <END_CALL> marker (even split across
    fragments). `end` is true only if the marker was the last thing in the reply."""

    def __init__(self):
        self.buf = ""
        self.end = False

    def feed(self, fragment):
        self.buf += fragment
        out = ""
        while True:
            i = self.buf.find("<think>")
            if i < 0:
                break
            j = self.buf.find("</think>", i)
            if j < 0:                                   # still inside a think block: hold it
                out, self.buf = out + self.buf[:i], self.buf[i:]
                return self._emit(out)
            self.buf = self.buf[:i] + self.buf[j + len("</think>"):]
        while (i := self.buf.find(MARKER)) >= 0:
            out += self.buf[:i]
            self.buf = self.buf[i + len(MARKER):]
            self.end = True
        k = self.buf.rfind("<")
        if k >= 0 and any(t.startswith(self.buf[k:]) for t in (MARKER, "<think>")):
            out, self.buf = out + self.buf[:k], self.buf[k:]      # a possible half tag: hold it
        else:
            out, self.buf = out + self.buf, ""
        return self._emit(out)

    def _emit(self, text):
        if re.search(r"\w", text):
            self.end = False
        return text

    def finish(self):
        self.buf = ""


class OllamaBrain:
    """A model through Ollama's chat API. By default on this machine only (the demo's engine, fully offline).

    `remote_ok` is the owner's explicit `ollama_remote_ok = true` in voice.toml: the whole conversation (the
    caller's words as text, the agent's replies and the instructions) then goes to the Ollama server the owner
    named, under the same address rules as a remote speech server (tts._endpoint): plain http only to a private,
    link-local or tailnet IP address, https to any host. `start` and `prime` both use this one address."""

    def __init__(self, model="gemma4:e4b", url="http://127.0.0.1:11434", timeout=60, remote_ok=False):
        _endpoint(url, remote_ok, noun="the Ollama server", setting="ollama_remote_ok",       # raises ValueError
                  leaves="the caller's words and the agent's replies", doc="docs/SPEECH-LINUX.md")
        self.model, self.url, self.timeout = model, url.rstrip("/"), timeout

    def start(self, system, messages):
        msgs = [{"role": "system", "content": system}] + messages
        return ThreadedBrainStream(lambda cancelled: self._run(msgs, cancelled))

    def prime(self, system, messages):
        """Load the model and its prompt cache with the real system prompt and a one-token answer, on a worker
        thread. The first real request of a call otherwise pays for both (measured: 8.8 s). Never raises, never
        speaks: the answer is thrown away."""
        msgs = [{"role": "system", "content": system}] + messages

        def go():
            payload = {"model": self.model, "messages": msgs, "stream": False, "keep_alive": "30m", "think": False,
                       "options": {"num_predict": 1, "temperature": 0.5}}
            try:
                try:
                    resp = self._post(payload)
                except urllib.error.HTTPError:
                    payload.pop("think")
                    resp = self._post(payload)
                with resp:
                    resp.read()
            except Exception:
                pass
        threading.Thread(target=go, daemon=True).start()

    def _post(self, payload):
        req = urllib.request.Request(self.url + "/api/chat", data=json.dumps(payload).encode(),
                                     headers={"content-type": "application/json"})
        return urllib.request.urlopen(req, timeout=self.timeout)

    def _run(self, msgs, cancelled):
        payload = {"model": self.model, "messages": msgs, "stream": True, "keep_alive": "30m", "think": False,
                   "options": {"num_predict": 200, "temperature": 0.5}}
        try:
            resp = self._post(payload)
        except urllib.error.HTTPError:
            payload.pop("think")                        # a model without a thinking switch rejects the field
            resp = self._post(payload)
        filt = LocalReplyFilter()
        with resp:
            for raw in resp:
                if cancelled.is_set():
                    return
                piece = json.loads(raw).get("message", {}).get("content", "")
                text = filt.feed(piece) if piece else ""
                if text:
                    yield BrainEvent("text", text)
        filt.finish()
        if filt.end:
            yield BrainEvent("end_call")
        yield BrainEvent("done")
