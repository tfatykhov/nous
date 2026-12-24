# F039 — Correction Learning Pipeline

**Status:** Implemented (PR #303)
**Inspired by:** Databricks MemAlign paper — dual-memory correction learning
**Branch:** `claude-job-33b2aaba`

## Overview

Nous extracts general principles from conversational corrections and keeps them as facts only. Inline detection runs after a turn. A separate extractor processes correction signals when a session ends.

## Architecture

### 3-Component Design

1. **Inline Correction Detection** (`monitor.py` — `detect_and_extract_correction`)
   - Runs in `post_turn` for an interactive chat turn outside background sessions, including streamed chat, the companion and Telegram
   - Pattern-matches user messages against correction indicators (e.g., "no, actually", "that's wrong", "i meant", "never do that")
   - On match → LLM micro-call to extract the principle
   - Submits the principle as an `inline_correction` fact

2. **Batch Correction Extractor** (`handlers/correction_extractor.py` — `CorrectionExtractor`)
   - Listens to `outcome_signals_detected` event
   - Requires an episode, a conversation with only interactive turns and a `corrected` signal. Mixed sessions are skipped. The owner's chat restored after a restart counts as interactive.
   - Uses LLM micro-call with episode summary + transcript tail + evidence
   - Extracts principle, subject and confidence for a `correction_extraction` fact

3. **Feedback-Aware Rubric Evaluation** (`handlers/rubric_evolver.py`)
   - Integrates correction signals into the self-evaluation rubric system
   - Correction frequency influences dimension weights over time

### Storage

Both paths submit a `rule` with tags `correction` and `auto:f039`. Inline facts use the time of the turn and link to the current episode when available. Session facts use the episode end time, falling back to the time of extraction. The minimum length after trimming is `NOUS_CORRECTION_MIN_PRINCIPLE_CHARS` (default 20) for both sources, including the fact writer. Admission still applies. Both extractors log when a rejected fact was not kept.

## Configuration

```python
# Settings
correction_extraction_enabled: bool = True  # Feature gate
```

Environment variable: `NOUS_CORRECTION_EXTRACTION_ENABLED`

## Files Changed

| File | Change |
|------|--------|
| `nous/cognitive/layer.py` | Added F039 inline correction detection in `post_turn` |
| `nous/cognitive/monitor.py` | Added `detect_and_extract_correction()` method + correction patterns |
| `nous/handlers/correction_extractor.py` | New — batch correction extractor handler |
| `nous/handlers/rubric_evolver.py` | New — feedback-aware rubric evolution |
| `nous/cognitive/rubric.py` | Rubric manager (F024 Phase 3b, used by F039) |
| `nous/config.py` | Added `correction_extraction_enabled` setting |
| `nous/main.py` | Handler registration |
| `tests/test_correction_extractor.py` | Unit tests for batch extractor |
| `tests/test_inline_correction.py` | Unit tests for inline detection |

## Correction Patterns Detected

```python
_CORRECTION_PATTERNS = [
    "no, actually", "that's wrong", "that's not right", "not what i",
    "you misunderstood", "i meant", "correction:", "no no",
    "wrong,", "that's incorrect", "don't do that", "never do that",
    "stop doing", "i said", "i already told you",
]
```

## Event Flow

```
User correction message
  → post_turn (inline path)
    → pattern match → LLM micro-call → fact admission

Session end → outcome_signals_detected event
  → CorrectionExtractor.handle (batch path)
    → filter corrected signals → LLM micro-call → fact admission
```

## Test Coverage

- `tests/test_correction_extractor.py` — batch extraction with mocked LLM
- `tests/test_inline_correction.py` — inline detection patterns and extraction
- `tests/test_cognitive_layer.py` — interactive turns and session origin

## Dependencies

- F024 (Critic Agent) — rubric system integration
- Event bus (`outcome_signals_detected`)
- Background LLM client for micro-calls
