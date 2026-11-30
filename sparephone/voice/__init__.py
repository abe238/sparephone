"""The reference voice agent: listens and talks on a call through the phone service.

One object, `session.CallSession`, owns the call's state machine and is the only code that touches the
call audio. The three swappable parts (speech to text, the language model, text to speech) are plain
interfaces in `interfaces.py`; adapters for real engines live in `stt.py`, `brain.py` and `tts.py`.
"""
