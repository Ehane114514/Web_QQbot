When working in the `agy-qq-bot` workspace:
- Default runtime data lives in `~/.agy-qq-bot` (override with `QQBOT_DATA_DIR` during isolated tests; never overwrite user config files in `~/.agy-qq-bot` during tests).
- Never use deprecated Gemini 1.5/2.0/2.5 model IDs; default to `gemini-4-hydrogen` for chat/vision/search, `gemini-nano-banana-2.1` for image generation, and `gemini-3.8-flash-tts` for speech synthesis.
- Preserve cross-platform compatibility (Linux, macOS, Windows): guard any Windows-only modules (`winreg`, `ctypes.windll`) behind `os.name == "nt"` and use `getattr(subprocess, "CREATE_NO_WINDOW", 0)`.
