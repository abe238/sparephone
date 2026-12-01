"""The three swappable parts and the line, as plain interfaces.

Every method is non-blocking: the session calls them from one thread, once per 20 ms step, and
engines that need a thread or a network call run it behind the interface. That keeps the session
deterministic and lets tests drive it with a fake clock.

SpeechToText.open() -> SttStream
    feed(frame)      one 20 ms frame of the caller's audio
    finish()         no more audio; a final result will appear in poll()
    poll() -> [SttEvent]   kind "partial", "final" (text) or "error"
    cancel()         drop the stream; later results are ignored
    call_started() / call_ended()    OPTIONAL, on the engine (not the stream); the session calls them through getattr, so
                     an engine without them needs no change. For an engine that goes cold when idle (Parakeet): between
                     the two calls it keeps itself warm with a tiny job, never ahead of a real transcription.

Brain.start(system, messages) -> BrainStream     messages: [{"role": "user"|"assistant", "content": str}]
    poll() -> [BrainEvent]  kind "text" (a fragment), "end_call", "done" or "failed"
    cancel()
    "end_call" is the model's only power and the only thing it can signal besides words.

TextToSpeech.open() -> TtsStream
    push(text)       the next sentence to speak
    finish()         no more sentences
    read(n) -> bytes up to n bytes of 16 kHz mono s16le audio that are ready now (may be b"")
    sentence_bytes   cumulative audio bytes at which each pushed sentence finished synthesizing
    done             finished, every sentence synthesized and every byte read
    failed           synthesis failed; what was already read stays valid
    cancel()         stop at once; nothing more is produced

Line (the only code that touches the call audio; see line.py)
    read_frames() -> [bytes]  the caller's audio that arrived since the last call, in 640 byte frames
    write(frame)     one frame of agent speech into the call
    flush()          ask the service to drop speech it has queued (the caller took the floor)
    hangup()         end the call
    closed() -> bool the call is over or the audio is gone
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class SttEvent:
    kind: str                 # "partial" | "final" | "error"
    text: str = ""
    alts: tuple = ()          # pager only: ((text, confidence, (word confidences...)), ...) best first, may be empty
    unknown: bool = False     # pager only: the recognizer's unknown token was in the result (closed phrase list)
    stats: dict = None        # pager debug log only: the engine's own numbers for the window (Whisper: no_speech_prob ...)
    why: str = ""             # kind "error" only: the exception's type name, never words (for the debug log)


@dataclass(frozen=True)
class Heard:
    """What a transcribe function may return instead of a plain string (only the pager asks for it)."""
    text: str
    alts: tuple = ()
    unknown: bool = False
    stats: dict = None


@dataclass(frozen=True)
class BrainEvent:
    kind: str                 # "text" | "end_call" | "done" | "failed"
    text: str = ""
