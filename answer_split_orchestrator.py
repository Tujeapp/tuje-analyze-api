# answer_split_orchestrator.py
"""
Split answer pipeline: evaluate / commit / advance.
Additive replacement for the fused process_user_answer_complete.
answer_processing_orchestrator.py (legacy submit-answer) is left untouched.

Chunk 1: structural split only.
- Button correctness still uses the existing linkage check (Chunk 2 replaces it).
- Voice verdict thresholds are PLACEHOLDERS (Rémi supplies real cutoffs).
"""
import asyncpg
import json
import logging
from typing import Dict, Optional

from adjustement_adjuster import TranscriptionAdjuster
from adjustement_types import TranscriptionAdjustRequest
from matching_answer_service import answer_matching_service
from gpt_fallback_service import gpt_fallback_service
from bonus_malus_engine import evaluate_interaction_bonus_malus
from interaction_scoring import binary_level0_score, compute_interaction_score
from notion_steps.engine import on_interaction_committed
from intent_vocab.hook import on_commit_credit_words
from notion_growth.engine import on_commit_grow_notions
from notion_growth.rules import GROWTH_GOALS
from intent_vocab.engine import on_interaction_committed as on_intent_interaction_committed
from story_cycle.engine import on_interaction_committed as on_story_interaction_committed
from advance_guard import EXISTING, OPEN, SESSION_DONE, retry_action
from models import InsufficientInteractionsError
from button_realization import find_entity_tokens, template_expected_ids, expected_word_verdict

from session_management import (
    answer_service,
    interaction_service,
    scoring_service,
    session_service,
)

from cycle_manager.cycle_creation import advance_to_next_interaction, load_existing_cycle, start_new_cycle
from cycle_manager.interaction_dispatcher import resolve_mode_and_purpose
from cycle_manager.cycle_completion import complete_cycle as cycle_completion_complete
from cycle_manager.cycle_calculations import (
    calculate_cycle_level,
    calculate_cycle_boredom,
    calculate_cycle_goal,
    resolve_cycle_level,
)
from session_context import SessionContext

logger = logging.getLogger(__name__)

# ---- Voice verdict thresholds (PLACEHOLDER — Rémi to supply real cutoffs) ----
VERDICT_PERFECT_MIN = 95
VERDICT_GOOD_MIN = 80      # == current match threshold
VERDICT_WRONG_MIN = 50
# below VERDICT_WRONG_MIN  ->  not_understood

MATCH_THRESHOLD = 80
SINGLE_BUTTON_TOLERANCE_SECONDS = 2.0
# singleButton timing bands (symmetric around the closest target timer).
SINGLE_BUTTON_ON_TIME_SECONDS = 0.25
SINGLE_BUTTON_CLOSE_SECONDS = 1.00
SINGLE_BUTTON_FAR_SECONDS = 2.00
GPT_THRESHOLD = 70


async def _fetch_mistakes_by_ids(mistake_ids, db_pool):
    """Resolve a list of mistake ids to brain_mistake records. Empty list in →
    empty out. Never raises: failure returns []."""
    if not mistake_ids:
        return []
    try:
        async with db_pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT id, name_fr, name_en, description_fr, description_en, type
                FROM brain_mistake
                WHERE id = ANY($1::varchar[]) AND live = TRUE
                ORDER BY name_fr ASC
            """, list(mistake_ids))
        return [
            {
                "id": r["id"],
                "name_fr": r["name_fr"] or "",
                "name_en": r["name_en"] or "",
                "description_fr": r["description_fr"],
                "description_en": r["description_en"],
                "type": r["type"],
            }
            for r in rows
        ]
    except Exception as e:
        logger.error(f"Mistake resolution failed: {e}")
        return []


async def _fetch_answer_type_and_mistakes(interaction_answer_id, db_pool):
    """Given a matched brain_interaction_answer.id, return (answer_type, mistakes).
    answer_type drives the verdict (answer quality); mistakes are the linguistic
    errors attached to that join row. Never raises — failure returns (None, [])
    so evaluate still succeeds."""
    if not interaction_answer_id:
        return None, []
    try:
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT answer_type, mistake_ids
                FROM brain_interaction_answer WHERE id = $1
            """, interaction_answer_id)
            if not row:
                return None, []
            answer_type = row["answer_type"]
            mistake_ids = row["mistake_ids"]
            mistakes = []
            if mistake_ids:
                mrows = await conn.fetch("""
                    SELECT id, name_fr, name_en, description_fr, description_en, type
                    FROM brain_mistake
                    WHERE id = ANY($1::varchar[]) AND live = TRUE
                    ORDER BY name_fr ASC
                """, list(mistake_ids))
                mistakes = [
                    {
                        "id": r["id"],
                        "name_fr": r["name_fr"] or "",
                        "name_en": r["name_en"] or "",
                        "description_fr": r["description_fr"],
                        "description_en": r["description_en"],
                        "type": r["type"],
                    }
                    for r in mrows
                ]
        return answer_type, mistakes
    except Exception as e:
        logger.error(f"answer_type/mistakes fetch failed for {interaction_answer_id}: {e}")
        return None, []


async def _fetch_vocab_mistakes(vocab_ids, db_pool):
    """Voice Tier 2a: given a list of matched vocab ids (from the adjuster),
    return the mistakes attached to any of those vocab records. Deterministic
    — reads `mistake_ids` off brain_vocab, resolves via brain_mistake. Never
    raises: failure returns []. Empty when no matched vocab carries mistakes."""
    if not vocab_ids:
        return []
    try:
        async with db_pool.acquire() as conn:
            # Collect all mistake_ids across the matched (live) vocab rows.
            rows = await conn.fetch("""
                SELECT mistake_ids FROM brain_vocab
                WHERE id = ANY($1::varchar[]) AND live = TRUE
            """, list(vocab_ids))
            all_ids = set()
            for r in rows:
                if r["mistake_ids"]:
                    all_ids.update(r["mistake_ids"])
            if not all_ids:
                return []
            mrows = await conn.fetch("""
                SELECT id, name_fr, name_en, description_fr, description_en, type
                FROM brain_mistake
                WHERE id = ANY($1::varchar[]) AND live = TRUE
                ORDER BY name_fr ASC
            """, list(all_ids))
        return [
            {
                "id": r["id"],
                "name_fr": r["name_fr"] or "",
                "name_en": r["name_en"] or "",
                "description_fr": r["description_fr"],
                "description_en": r["description_en"],
                "type": r["type"],
            }
            for r in mrows
        ]
    except Exception as e:
        logger.error(f"Tier-2a vocab-mistake fetch failed: {e}")
        return []


async def _fetch_tier2b_mistakes(vocab_ids, brain_interaction_id, db_pool):
    """Voice Tier 2b (attribute-diff mistakes): for each matched vocab, find
    its important=true attributes. Any attribute NOT in the interaction's
    expected_attribute_ids is an 'odd' attribute — pointing at a specific
    linguistic error tied to that vocab. Look up brain_attribute_mistake for
    each (odd_attr, vocab, any_expected) triple; resolve mistake_ids to
    brain_mistake records. Silent on no lookup match (no fallthrough).
    Returns a tuple: (mistakes_list, attr_mistake_ids_list) — the second element
    lists the brain_attribute_mistake row ids that fired, used to route Tier-2
    answer hints. Never raises: failure returns ([], [])."""
    if not vocab_ids or not brain_interaction_id:
        return [], []
    try:
        async with db_pool.acquire() as conn:
            # Step 1: interaction's expected attributes.
            expected_row = await conn.fetchrow("""
                SELECT expected_attribute_ids
                FROM brain_interaction WHERE id = $1
            """, brain_interaction_id)
            if not expected_row or not expected_row["expected_attribute_ids"]:
                return [], []
            expected_ids = set(expected_row["expected_attribute_ids"])

            # Step 2: for each matched vocab, fetch its attribute_ids.
            vocab_rows = await conn.fetch("""
                SELECT id, attribute_ids
                FROM brain_vocab
                WHERE id = ANY($1::varchar[]) AND live = TRUE
            """, list(vocab_ids))
            if not vocab_rows:
                return [], []

            # Step 3: collect (vocab_id, odd_attr_id) pairs — filter to important=true only.
            #   "odd" = attribute on user's vocab NOT in expected_attribute_ids.
            all_attr_ids = set()
            vocab_to_attrs = {}
            for row in vocab_rows:
                attrs = row["attribute_ids"] or []
                vocab_to_attrs[row["id"]] = attrs
                all_attr_ids.update(attrs)
            if not all_attr_ids:
                return [], []
            attr_rows = await conn.fetch("""
                SELECT id, important
                FROM brain_attribute
                WHERE id = ANY($1::varchar[]) AND live = TRUE
            """, list(all_attr_ids))
            important_attrs = {r["id"] for r in attr_rows if r["important"]}

            odd_pairs = []  # list of (vocab_id, odd_attr_id)
            for vocab_id, attrs in vocab_to_attrs.items():
                for attr_id in attrs:
                    if attr_id in important_attrs and attr_id not in expected_ids:
                        odd_pairs.append((vocab_id, attr_id))
            if not odd_pairs:
                return [], []

            # Step 4: look up brain_attribute_mistake for each (odd_attr, vocab) pair
            #   restricted to attribute_expected_id ∈ expected_ids. Aggregate mistake_ids.
            mistake_ids = set()
            attr_mistake_ids = set()
            for vocab_id, odd_attr_id in odd_pairs:
                mrows = await conn.fetch("""
                    SELECT id, mistake_id
                    FROM brain_attribute_mistake
                    WHERE live = TRUE
                      AND attribute_matched_id = $1
                      AND vocab_matched_id = $2
                      AND attribute_expected_id = ANY($3::varchar[])
                """, odd_attr_id, vocab_id, list(expected_ids))
                for mr in mrows:
                    attr_mistake_ids.add(mr["id"])
                    if mr["mistake_id"]:
                        mistake_ids.add(mr["mistake_id"])
            if not mistake_ids:
                return [], sorted(attr_mistake_ids)

            # Step 5: resolve to full mistake records.
            resolved = await conn.fetch("""
                SELECT id, name_fr, name_en, description_fr, description_en, type
                FROM brain_mistake
                WHERE id = ANY($1::varchar[]) AND live = TRUE
                ORDER BY name_fr ASC
            """, list(mistake_ids))
        return [
            {
                "id": r["id"],
                "name_fr": r["name_fr"] or "",
                "name_en": r["name_en"] or "",
                "description_fr": r["description_fr"],
                "description_en": r["description_en"],
                "type": r["type"],
            }
            for r in resolved
        ], sorted(attr_mistake_ids)
    except Exception as e:
        logger.error(f"Tier-2b attribute-diff fetch failed: {e}")
        return [], []


def _answer_type_to_verdict(answer_type: str) -> str:
    """Answer quality → verdict. Mirrors the button model: perfect/good are
    correct; false good/wrong are 'wrong'. (Similarity only decided we matched
    this answer; answer_type decides whether the answer is any good.)"""
    if answer_type == "perfect":
        return "perfect"
    if answer_type == "good":
        return "good"
    # 'false good' and 'wrong' are both wrong-quality answers
    return "wrong"


def _voice_verdict(similarity: float) -> str:
    if similarity >= VERDICT_PERFECT_MIN:
        return "perfect"
    if similarity >= VERDICT_GOOD_MIN:
        return "good"
    if similarity >= VERDICT_WRONG_MIN:
        return "wrong"
    return "not_understood"


# ============================================================================
# EVALUATE
# ============================================================================

async def evaluate_user_answer(
    interaction_id: str,
    user_id: str,
    db_pool: asyncpg.Pool,
    answer_mode_used: str = "voice",
    original_transcript: Optional[str] = None,
    selected_answer_id: Optional[str] = None,
    tapped_at_seconds: Optional[float] = None,
    selected_vocab_id: Optional[str] = None,
    debug: bool = False,
) -> Dict:
    """Evaluate one attempt. Creates the answer row, increments the attempt
    counter, returns a verdict + provisional similarity. Does NOT complete or
    advance. Retry = call again."""
    answer_id = await answer_service.create_answer(
        interaction_id=interaction_id,
        user_id=user_id,
        db_pool=db_pool,
        answer_mode_used=answer_mode_used,
        original_transcript=original_transcript,
        selected_answer_id=selected_answer_id,
        tapped_at_seconds=tapped_at_seconds,
    )
    await interaction_service.increment_attempt_count(interaction_id, db_pool)

    if answer_mode_used == "voice":
        return await _evaluate_voice(interaction_id, user_id, answer_id, original_transcript, db_pool, debug=debug)
    elif answer_mode_used == "multipleButtons":
        return await _evaluate_multiple_buttons(interaction_id, answer_id, selected_answer_id, db_pool,
                                                selected_vocab_id=selected_vocab_id)
    elif answer_mode_used == "singleButton":
        return await _evaluate_single_button(interaction_id, answer_id, tapped_at_seconds, db_pool)
    else:
        raise ValueError(f"Unknown answer_mode_used: {answer_mode_used}")


async def _evaluate_voice(interaction_id, user_id, answer_id, original_transcript, db_pool, debug: bool = False) -> Dict:
    if not original_transcript:
        raise ValueError("original_transcript is required for voice mode")

    # The adjuster and matcher look up brain_interaction / brain_interaction_answer,
    # which are keyed by BRAIN interaction id. `interaction_id` here is the
    # session_interaction id, so resolve to the brain id for those lookups.
    # (create_answer / update_answer_* still use the session id — they key on
    # session_answer / session_interaction — so those calls are unchanged.)
    async with db_pool.acquire() as conn:
        irow = await conn.fetchrow("""
            SELECT si.brain_interaction_id, bi.expected_vocab_id
            FROM session_interaction si
            LEFT JOIN brain_interaction bi ON bi.id = si.brain_interaction_id
            WHERE si.id = $1
        """, interaction_id)
    brain_interaction_id = irow["brain_interaction_id"] if irow else None
    expected_vocab_ids = (irow["expected_vocab_id"] if irow else None) or []
    if not brain_interaction_id:
        raise ValueError(f"No brain_interaction_id for session interaction {interaction_id}")

    adjuster = TranscriptionAdjuster()
    adjustment_result = await adjuster.adjust_transcription(
        request=TranscriptionAdjustRequest(
            original_transcript=original_transcript,
            interaction_id=brain_interaction_id,
            user_id=user_id,
        ),
        pool=db_pool,
    )
    await answer_service.update_answer_with_adjustment(
        answer_id=answer_id,
        adjusted_transcript=adjustment_result.adjusted_transcript,
        completed_transcript=adjustment_result.completed_transcript,
        vocabulary_found=json.dumps([v.dict() for v in adjustment_result.list_of_vocabulary]),
        entities_found=json.dumps([e.dict() for e in adjustment_result.list_of_entities]),
        notion_matches=json.dumps(adjustment_result.list_of_notion_matches),
        db_pool=db_pool,
    )

    matching_result = await answer_matching_service.match_completed_transcript(
        interaction_id=brain_interaction_id,
        completed_transcript=adjustment_result.completed_transcript,
        threshold=MATCH_THRESHOLD,
    )
    similarity = matching_result.get("similarity_score") or 0

    # Match quality (similarity) tells us WHETHER we identified the answer;
    # answer_type tells us the QUALITY of that answer. Verdict = answer quality.
    match_found = bool(matching_result.get("match_found"))
    interaction_answer_id = matching_result.get("interaction_answer_id")

    answer_type, mistakes = await _fetch_answer_type_and_mistakes(
        interaction_answer_id, db_pool
    )

    # Which tier resolved this answer — drives Answer-button hint routing.
    tier = None
    attribute_mistake_ids = []

    if not match_found or answer_type is None:
        verdict = "not_understood"
        # Tier 2a: no answer match, but the adjuster may have matched vocab —
        # surface any mistakes authored on those vocab records.
        vocab_ids = [v.id for v in adjustment_result.list_of_vocabulary] if adjustment_result.list_of_vocabulary else []
        if vocab_ids:
            vocab_mistakes = await _fetch_vocab_mistakes(vocab_ids, db_pool)
            if vocab_mistakes:
                seen = {m["id"] for m in mistakes}
                mistakes.extend(m for m in vocab_mistakes if m["id"] not in seen)
            # Tier 2b (inferred, attribute-diff): only if Tier 2a returned nothing.
            # Compare user's important attributes against interaction's expected;
            # look up brain_attribute_mistake per (odd_attr, vocab) triple.
            if not mistakes:
                tier2b, tier2b_attr_ids = await _fetch_tier2b_mistakes(
                    vocab_ids, brain_interaction_id, db_pool
                )
                attribute_mistake_ids = tier2b_attr_ids
                if tier2b:
                    seen = {m["id"] for m in mistakes}
                    mistakes.extend(m for m in tier2b if m["id"] not in seen)
        # Tier 2 = a mistake was surfaced without an answer match (2a or 2b).
        if mistakes:
            tier = 2
    else:
        verdict = _answer_type_to_verdict(answer_type)
        tier = 1
        # Template answer + expected words: matching saw only the entity slot
        # ("c'est ma entityfamilymember"); the word itself is in the adjuster's
        # vocab list. A correct template said with a non-expected word is wrong.
        if expected_vocab_ids and verdict in ("perfect", "good"):
            details = matching_result.get("answer_details") or {}
            matched_fr = details.get("transcription_fr")
            if find_entity_tokens(matched_fr or ""):
                found_ids = [v.id for v in (adjustment_result.list_of_vocabulary or [])]
                async with db_pool.acquire() as conn:
                    attrs = await conn.fetchval(
                        "SELECT attribute_ids FROM brain_answer WHERE id = $1",
                        matching_result.get("answer_id"),
                    )
                    hits = await template_expected_ids(conn, matched_fr, attrs, expected_vocab_ids)
                if expected_word_verdict(found_ids, hits) is False:
                    logger.info(
                        f"voice: {interaction_id} matched template '{matched_fr}' but none of the "
                        f"expected words {sorted(hits)} was said (found {found_ids}) — verdict wrong")
                    verdict = "wrong"

    # Persist matching + the verdict together, now that the verdict is settled
    # (it depends on answer_type, which is only known after the fetch above).
    await answer_service.update_answer_with_matching(
        answer_id=answer_id,
        similarity_score=similarity,
        matched_answer_id=matching_result.get("answer_id"),
        db_pool=db_pool,
        verdict=verdict,
    )

    # Tier 2c / Tier 3: intent identification.
    # Tier 2c — vocab-derived intent (adjuster already computed the intersection).
    # If it produced any intent, we surface it and DO NOT invoke GPT.
    # Tier 3 — only if Tier 2c produced nothing: GPT infers intent + makes_sense.
    matched_intents = []
    makes_sense = None
    interpretation = None
    gpt_used = False

    vocab_intent_ids = list(adjustment_result.list_of_intent_matches or [])
    if vocab_intent_ids:
        matched_intents = await _fetch_intents_by_ids(vocab_intent_ids, db_pool)
        # Tier 2c — vocab-derived intent. Only claims the tier if nothing
        # stronger (Tier 1 answer match, or Tier 2a/2b mistakes) already did.
        if tier is None:
            tier = 2
    elif verdict == "not_understood":
        matched_intents, makes_sense, interpretation, gpt_used = await _run_gpt_tier3(
            brain_interaction_id, original_transcript, db_pool
        )
        # Tier 3 — GPT ran, but a concrete mistake diagnosis (2a/2b) outranks it
        # for hint routing: never overwrite a tier already claimed by mistakes.
        if gpt_used and tier is None:
            tier = 3

    debug_payload = None
    if debug:
        debug_payload = {
            "adjusted_transcript": adjustment_result.adjusted_transcript,
            "vocab_matched": [
                {"id": v.id, "transcription_fr": v.transcription_fr}
                for v in (adjustment_result.list_of_vocabulary or [])
            ],
            "notion_matches": list(adjustment_result.list_of_notion_matches or []),
            "intent_matches": list(adjustment_result.list_of_intent_matches or []),
        }

    return {
        "answer_id": answer_id,
        "verdict": verdict,
        "similarity_score": similarity,
        "gpt_used": gpt_used,
        "interpretation": interpretation,
        "mistakes": mistakes,
        "matched_intents": matched_intents,
        "makes_sense": makes_sense,
        "tier": tier,
        "interaction_answer_id": interaction_answer_id,
        "attribute_mistake_ids": attribute_mistake_ids,
        "debug": debug_payload,
        "status": "evaluated",
    }


async def _run_gpt_tier3(brain_interaction_id, original_transcript, db_pool):
    """Tier 3: GPT infers intent from expected candidates + coherence signal.
    Fires ONLY when Tier 2c produced no intent match. Returns:
      (matched_intents: list[{id, name}], makes_sense: bool | None,
       interpretation: str | None, gpt_used: bool)
    Never raises — on failure returns ([], None, None, False)."""
    try:
        result = await gpt_fallback_service.analyze_intent(
            interaction_id=brain_interaction_id,
            original_transcript=original_transcript,
            threshold=GPT_THRESHOLD,
            pool=db_pool,
        )
        matched_intents = []
        if result.get("intent_matched") and result.get("intent_id"):
            matched_intents = [{
                "id": result["intent_id"],
                "name": result.get("intent_name") or "",
            }]
        interpretation = (
            result.get("gpt_reasoning")
            if result.get("intent_matched")
            else result.get("gpt_alternative_interpretation")
        )
        makes_sense = result.get("makes_sense")
        return matched_intents, makes_sense, interpretation, True
    except Exception as e:
        logger.error(f"Tier 3 GPT call failed: {e}")
        return [], None, None, False


async def _fetch_intents_by_ids(intent_ids, db_pool):
    """Tier 2c: resolve vocab-derived intent IDs to {id, name} records."""
    if not intent_ids:
        return []
    try:
        async with db_pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT id, name FROM brain_intent
                WHERE id = ANY($1::varchar[]) AND live = TRUE
            """, list(intent_ids))
        return [{"id": r["id"], "name": r["name"] or ""} for r in rows]
    except Exception as e:
        logger.error(f"Intent resolution failed: {e}")
        return []


async def _evaluate_multiple_buttons(interaction_id, answer_id, selected_answer_id, db_pool,
                                     selected_vocab_id: Optional[str] = None) -> Dict:
    if not selected_answer_id:
        raise ValueError("selected_answer_id is required for multipleButtons mode")

    # CHUNK 2: correctness + score derive from answer_type (not linkage).
    # Live answer_type values: 'perfect' | 'good' | 'false good' | 'wrong'.
    # Also fetch the join-row id + mistake_ids so we can surface button mistakes
    # (same model as voice Tier 1 — mistakes are authored on brain_interaction_answer).
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT bia.id AS interaction_answer_id, bia.answer_type, bia.mistake_ids,
                   ba.transcription_fr, ba.attribute_ids, bi.expected_vocab_id
            FROM session_interaction si
            JOIN brain_interaction bi ON bi.id = si.brain_interaction_id
            JOIN brain_interaction_answer bia
              ON bia.interaction_id = si.brain_interaction_id AND bia.answer_id = $2
            JOIN brain_answer ba ON ba.id = bia.answer_id
            WHERE si.id = $1
        """, interaction_id, selected_answer_id)

    answer_type = row["answer_type"] if row else None
    button_mistake_ids = (row["mistake_ids"] if row else None) or []

    # answer_type -> (score, verdict). perfect/good = correct; false good/wrong = wrong.
    type_map = {
        "perfect":    (100.0, "perfect"),
        "good":       (70.0,  "good"),
        "false good": (50.0,  "wrong"),
        "wrong":      (30.0,  "wrong"),
    }

    # A borrowed distractor (frame-swap wrong-vocab, or a story wrong-conversation
    # answer) is a REAL brain_answer that simply has no join row for THIS
    # interaction. That missing row — not a sentinel id — is how we detect it.
    is_borrowed = False
    if answer_type is None:
        async with db_pool.acquire() as conn:
            source_exists = await conn.fetchval(
                "SELECT answer_optimum_level FROM brain_answer WHERE id = $1",
                selected_answer_id,
            )
            is_borrowed = source_exists is not None
        if is_borrowed:
            # Legitimate distractor: from the learner's view an ordinary wrong.
            logger.info(
                f"multipleButtons: {selected_answer_id} is a borrowed distractor "
                f"(real answer, not linked to {interaction_id}) — scoring as wrong"
            )
            score, verdict = 30.0, "wrong"
        else:
            # Genuinely bogus id — not an answer at all.
            logger.warning(f"multipleButtons: answer {selected_answer_id} not linked to interaction {interaction_id}")
            score, verdict = 0.0, "wrong"
    else:
        score, verdict = type_map.get(answer_type, (0.0, "wrong"))
        if answer_type not in type_map:
            logger.warning(f"multipleButtons: unknown answer_type '{answer_type}' — scoring 0")

    # Template button: its id is the template's, so answer_type alone can't tell
    # which word filled it. New clients send selected_vocab_id; old ones don't
    # (None → today's behaviour).
    if row and selected_vocab_id is not None and answer_type in ("perfect", "good"):
        async with db_pool.acquire() as conn:
            hits = await template_expected_ids(
                conn, row["transcription_fr"], row["attribute_ids"], row["expected_vocab_id"])
        if expected_word_verdict([selected_vocab_id], hits) is False:
            logger.info(
                f"multipleButtons: {selected_answer_id} filled with {selected_vocab_id}, not an "
                f"expected word {sorted(hits)} — scoring as wrong")
            score, verdict = type_map["false good"]
    if selected_vocab_id is not None:
        await answer_service.update_answer_selected_vocab(answer_id, selected_vocab_id, db_pool)

    await answer_service.update_answer_with_matching(
        answer_id=answer_id,
        similarity_score=score,
        # WHICH answer they gave — not "they were right". Recorded unconditionally,
        # mirroring voice. Safe now that _commit_recap reads the persisted verdict
        # instead of inferring correctness from this field, and FK-safe because
        # distractor ids are real brain_answer ids.
        matched_answer_id=selected_answer_id,
        db_pool=db_pool,
        verdict=verdict,
    )

    mistakes = await _fetch_mistakes_by_ids(button_mistake_ids, db_pool)

    return {
        "answer_id": answer_id,
        "verdict": verdict,
        "similarity_score": score,
        "gpt_used": False,
        "interpretation": None,
        "mistakes": mistakes,
        "status": "evaluated",
    }


async def _evaluate_single_button(interaction_id, answer_id, tapped_at_seconds, db_pool) -> Dict:
    if tapped_at_seconds is None:
        raise ValueError("tapped_at_seconds is required for singleButton mode")

    # A single-button interaction can have SEVERAL valid tap moments (answers
    # with different timer_seconds, >=2s apart). Grade the tap against the
    # CLOSEST target (Interpretation A). Timing bands (symmetric around target):
    #   <= 0.25s  on time     -> perfect (100)
    #   <= 1.00s  very close   -> good    (70)
    #   <= 2.00s  far          -> wrong   (30)
    #   >  2.00s  not there    -> not_understood (0)
    async with db_pool.acquire() as conn:
        targets = await conn.fetch("""
            SELECT ba.id, ba.timer_seconds
            FROM brain_interaction_answer bia
            JOIN brain_answer ba ON bia.answer_id = ba.id
            WHERE bia.interaction_id = (
                SELECT brain_interaction_id FROM session_interaction WHERE id = $1
            )
            AND ba.timer_seconds IS NOT NULL
        """, interaction_id)

    if not targets:
        await answer_service.update_answer_with_matching(
            answer_id=answer_id, similarity_score=0.0, matched_answer_id=None, db_pool=db_pool,
            verdict="not_understood",
        )
        return {"answer_id": answer_id, "verdict": "not_understood", "similarity_score": 0.0,
                "gpt_used": False, "interpretation": None, "mistakes": [], "status": "evaluated"}

    # Closest target wins.
    closest = min(targets, key=lambda r: abs(tapped_at_seconds - float(r["timer_seconds"])))
    delta = abs(tapped_at_seconds - float(closest["timer_seconds"]))

    if delta <= SINGLE_BUTTON_ON_TIME_SECONDS:
        score, verdict = 100.0, "perfect"
    elif delta <= SINGLE_BUTTON_CLOSE_SECONDS:
        score, verdict = 70.0, "good"
    elif delta <= SINGLE_BUTTON_FAR_SECONDS:
        score, verdict = 30.0, "wrong"
    else:
        score, verdict = 0.0, "not_understood"

    await answer_service.update_answer_with_matching(
        answer_id=answer_id,
        similarity_score=score,
        matched_answer_id=closest["id"] if verdict in ("perfect", "good") else None,
        db_pool=db_pool,
        verdict=verdict,
    )

    return {"answer_id": answer_id,
            "verdict": verdict,
            "similarity_score": score,
            "gpt_used": False, "interpretation": None, "mistakes": [], "status": "evaluated"}


# ============================================================================
# COMMIT
# ============================================================================

async def commit_answer(interaction_id: str, answer_id: str, db_pool: asyncpg.Pool) -> Dict:
    """Lock the chosen attempt and complete the interaction. Does NOT advance.
    Idempotent: re-committing an already-completed interaction returns its recap."""
    async with db_pool.acquire() as conn:
        interaction = await conn.fetchrow("""
            SELECT si.status, si.cycle_id, sc.cycle_level, sc.cycle_goal,
                   bi.interaction_optimum_level
            FROM session_interaction si
            JOIN session_cycle sc ON si.cycle_id = sc.id
            JOIN brain_interaction bi ON si.brain_interaction_id = bi.id
            WHERE si.id = $1
        """, interaction_id)
    if not interaction:
        raise ValueError(f"Interaction not found: {interaction_id}")

    if interaction["status"] == "completed":
        logger.info(f"commit_answer: {interaction_id} already completed — returning existing recap")
        return await _commit_recap(interaction_id, db_pool)

    async with db_pool.acquire() as conn:
        # The chosen answer's level rides on the same query: the tapped button
        # for multipleButtons, the matched answer otherwise.
        answer = await conn.fetchrow("""
            SELECT sa.answer_mode_used, sa.similarity_score, sa.matched_answer_id,
                   sa.selected_answer_id, sa.tapped_at_seconds, sa.user_id,
                   sa.verdict,
                   ba.answer_optimum_level AS chosen_answer_optimum_level
            FROM session_answer sa
            LEFT JOIN brain_answer ba ON ba.id = CASE
                WHEN sa.answer_mode_used = 'multipleButtons' THEN sa.selected_answer_id
                ELSE sa.matched_answer_id
            END
            WHERE sa.id = $1
        """, answer_id)
    if not answer:
        raise ValueError(f"Answer not found: {answer_id}")

    mode = answer["answer_mode_used"]
    similarity = float(answer["similarity_score"] or 0)
    matched_answer_id = answer["matched_answer_id"]
    selected_answer_id = answer["selected_answer_id"]
    user_level = interaction["cycle_level"]
    verdict = answer["verdict"]

    # Level-0 is scored binary on the evaluate verdict (voice and multipleButtons
    # only): the interaction's level is 0, or the chosen answer's level is 0.
    # NULL is never treated as 0 — it keeps the normal 3-phase model.
    level0_trigger = None
    if interaction["interaction_optimum_level"] is not None and interaction["interaction_optimum_level"] == 0:
        level0_trigger = "interaction"
    elif answer["chosen_answer_optimum_level"] is not None and answer["chosen_answer_optimum_level"] == 0:
        level0_trigger = "answer"

    if mode == "multipleButtons":
        # 3-phase model, same as voice — but keyed off selected_answer_id (the
        # button they tapped), because matched_answer_id is a different notion
        # here and the level we need belongs to the answer they actually chose.
        method = "multiple_buttons"
        if selected_answer_id and level0_trigger:
            score = binary_level0_score(verdict)
            logger.info(f"level-0 binary score: {verdict} -> {score} (trigger={level0_trigger})")
        elif selected_answer_id:
            async with db_pool.acquire() as conn:
                brow = await conn.fetchrow("""
                    SELECT si.interaction_score      AS prior_score,
                           bi.interaction_optimum_level,
                           ba.answer_optimum_level,
                           s.modulo
                    FROM session_interaction si
                    JOIN session s            ON si.session_id = s.id
                    JOIN brain_interaction bi ON si.brain_interaction_id = bi.id
                    JOIN brain_answer ba      ON ba.id = $2
                    WHERE si.id = $1
                """, interaction_id, selected_answer_id)

            # A tapped button should always resolve to an answer with level data.
            # If it doesn't, that's a content/data problem — we can't score
            # reliably, so mark incomplete rather than invent a number.
            if (brow is None
                    or brow["answer_optimum_level"] is None
                    or brow["interaction_optimum_level"] is None):
                logger.warning(
                    f"commit_answer: selected answer {selected_answer_id} on "
                    f"{interaction_id} is missing optimum-level data — cannot "
                    f"score, marking incomplete"
                )
                await answer_service.mark_as_final_answer(
                    answer_id=answer_id, processing_method=method,
                    cost_saved=0.002, db_pool=db_pool)
                await interaction_service.mark_interaction_incomplete(
                    interaction_id=interaction_id, final_answer_id=answer_id,
                    db_pool=db_pool)
                if interaction["cycle_goal"] == "notion":
                    await _notion_step_hook(interaction_id, answer_id, db_pool)
                await _intent_vocab_hook(interaction_id, answer_id, db_pool)
                if interaction["cycle_goal"] in GROWTH_GOALS:
                    await _notion_growth_hook(interaction_id, answer_id, db_pool)
                if interaction["cycle_goal"] == "intent":
                    await _intent_replan_hook(interaction_id, answer_id, db_pool)
                if interaction["cycle_goal"] == "story":
                    await _story_replan_hook(interaction_id, answer_id, db_pool)
                return await _commit_recap(interaction_id, db_pool)

            gross = brow["prior_score"] if brow["prior_score"] is not None else 100
            bm = await evaluate_interaction_bonus_malus(
                session_interaction_id=interaction_id,
                user_level=user_level,          # = cycle_level
                db_pool=db_pool,
            )
            result = compute_interaction_score(
                gross_score=gross,
                answer_opt=brow["answer_optimum_level"],
                interaction_opt=brow["interaction_optimum_level"],
                cycle_level=user_level,
                bonus_total=bm["bonus_total"],
                malus_total=bm["malus_total"],
                modulo=float(brow["modulo"] or 0),
            )
            score = result["interaction_score"]
        else:
            # No recorded selection (shouldn't happen) — keep the old behaviour
            # rather than fail the commit.
            score = int(round(similarity))
    elif mode == "singleButton":
        # Score was derived from the closest timing band at evaluate and stored
        # on the answer's similarity_score. Use it directly (mirrors multipleButtons)
        # instead of recomputing against an arbitrary LIMIT 1 timer.
        score = int(round(similarity))
        method = "single_button"
    else:  # voice — 3-phase model, gated on a matched answer
        if matched_answer_id and level0_trigger:
            score = binary_level0_score(verdict)
            logger.info(f"level-0 binary score: {verdict} -> {score} (trigger={level0_trigger})")
            await answer_service.mark_as_final_answer(
                answer_id=answer_id, processing_method="answer_match",
                cost_saved=0.002, db_pool=db_pool)
            await interaction_service.complete_interaction(
                interaction_id=interaction_id, final_answer_id=answer_id,
                interaction_score=score, db_pool=db_pool)
            if interaction["cycle_goal"] == "notion":
                await _notion_step_hook(interaction_id, answer_id, db_pool)
            await _intent_vocab_hook(interaction_id, answer_id, db_pool)
            if interaction["cycle_goal"] in GROWTH_GOALS:
                await _notion_growth_hook(interaction_id, answer_id, db_pool)
            if interaction["cycle_goal"] == "intent":
                await _intent_replan_hook(interaction_id, answer_id, db_pool)
            if interaction["cycle_goal"] == "story":
                await _story_replan_hook(interaction_id, answer_id, db_pool)
        elif matched_answer_id:
            async with db_pool.acquire() as conn:
                srow = await conn.fetchrow("""
                    SELECT si.interaction_score      AS prior_score,
                           bi.interaction_optimum_level,
                           ba.answer_optimum_level,
                           s.modulo
                    FROM session_interaction si
                    JOIN session s            ON si.session_id = s.id
                    JOIN brain_interaction bi ON si.brain_interaction_id = bi.id
                    JOIN brain_answer ba      ON ba.id = $2
                    WHERE si.id = $1
                """, interaction_id, matched_answer_id)

            # A matched answer should always carry level data. If it doesn't,
            # that's a content/data problem, not a user "forced past" — we can't
            # score reliably, so we log and mark incomplete (same end state).
            if (srow is None
                    or srow["answer_optimum_level"] is None
                    or srow["interaction_optimum_level"] is None):
                logger.warning(
                    f"commit_answer: matched answer {matched_answer_id} on "
                    f"{interaction_id} is missing optimum-level data — cannot "
                    f"score, marking incomplete"
                )
                await answer_service.mark_as_final_answer(
                    answer_id=answer_id, processing_method="answer_match",
                    cost_saved=0.002, db_pool=db_pool)
                await interaction_service.mark_interaction_incomplete(
                    interaction_id=interaction_id, final_answer_id=answer_id,
                    db_pool=db_pool)
                if interaction["cycle_goal"] == "notion":
                    await _notion_step_hook(interaction_id, answer_id, db_pool)
                await _intent_vocab_hook(interaction_id, answer_id, db_pool)
                if interaction["cycle_goal"] in GROWTH_GOALS:
                    await _notion_growth_hook(interaction_id, answer_id, db_pool)
                if interaction["cycle_goal"] == "intent":
                    await _intent_replan_hook(interaction_id, answer_id, db_pool)
                if interaction["cycle_goal"] == "story":
                    await _story_replan_hook(interaction_id, answer_id, db_pool)
                return await _commit_recap(interaction_id, db_pool)

            gross = srow["prior_score"] if srow["prior_score"] is not None else 100
            bm = await evaluate_interaction_bonus_malus(
                session_interaction_id=interaction_id,
                user_level=user_level,          # = cycle_level
                db_pool=db_pool,
            )
            result = compute_interaction_score(
                gross_score=gross,
                answer_opt=srow["answer_optimum_level"],
                interaction_opt=srow["interaction_optimum_level"],
                cycle_level=user_level,
                bonus_total=bm["bonus_total"],
                malus_total=bm["malus_total"],
                modulo=float(srow["modulo"] or 0),
            )
            await answer_service.mark_as_final_answer(
                answer_id=answer_id, processing_method="answer_match",
                cost_saved=0.002, db_pool=db_pool)
            await interaction_service.complete_interaction(
                interaction_id=interaction_id, final_answer_id=answer_id,
                interaction_score=result["interaction_score"], db_pool=db_pool)
            if interaction["cycle_goal"] == "notion":
                await _notion_step_hook(interaction_id, answer_id, db_pool)
            await _intent_vocab_hook(interaction_id, answer_id, db_pool)
            if interaction["cycle_goal"] in GROWTH_GOALS:
                await _notion_growth_hook(interaction_id, answer_id, db_pool)
            if interaction["cycle_goal"] == "intent":
                await _intent_replan_hook(interaction_id, answer_id, db_pool)
            if interaction["cycle_goal"] == "story":
                await _story_replan_hook(interaction_id, answer_id, db_pool)
        else:
            # No matched answer — user forced past. Incomplete, unscored.
            await answer_service.mark_as_final_answer(
                answer_id=answer_id, processing_method="answer_match",
                cost_saved=0.002, db_pool=db_pool)
            await interaction_service.mark_interaction_incomplete(
                interaction_id=interaction_id, final_answer_id=answer_id,
                db_pool=db_pool)
            if interaction["cycle_goal"] == "notion":
                await _notion_step_hook(interaction_id, answer_id, db_pool)
            await _intent_vocab_hook(interaction_id, answer_id, db_pool)
            if interaction["cycle_goal"] in GROWTH_GOALS:
                await _notion_growth_hook(interaction_id, answer_id, db_pool)
            if interaction["cycle_goal"] == "intent":
                await _intent_replan_hook(interaction_id, answer_id, db_pool)
            if interaction["cycle_goal"] == "story":
                await _story_replan_hook(interaction_id, answer_id, db_pool)
        return await _commit_recap(interaction_id, db_pool)

    # Button modes only (voice returns early above): shared completion tail.
    await answer_service.mark_as_final_answer(
        answer_id=answer_id, processing_method=method, cost_saved=0.002, db_pool=db_pool)
    await interaction_service.complete_interaction(
        interaction_id=interaction_id, final_answer_id=answer_id,
        interaction_score=score, db_pool=db_pool)
    if interaction["cycle_goal"] == "notion":
        await _notion_step_hook(interaction_id, answer_id, db_pool)
    await _intent_vocab_hook(interaction_id, answer_id, db_pool)
    if interaction["cycle_goal"] in GROWTH_GOALS:
        await _notion_growth_hook(interaction_id, answer_id, db_pool)
    if interaction["cycle_goal"] == "intent":
        await _intent_replan_hook(interaction_id, answer_id, db_pool)
    if interaction["cycle_goal"] == "story":
        await _story_replan_hook(interaction_id, answer_id, db_pool)

    return await _commit_recap(interaction_id, db_pool)


async def _notion_step_hook(interaction_id: str, answer_id: str, db_pool: asyncpg.Pool) -> None:
    """Notion-step evidence + tail re-plan (spec §4.4). Runs after the commit
    (complete OR incomplete — a failed step still gets re-planned), on its own
    connection; any failure is logged and the commit stands."""
    try:
        async with db_pool.acquire() as conn:
            await on_interaction_committed(conn, interaction_id, answer_id)
    except Exception:
        logger.error(f"notion-step hook failed for {interaction_id} — commit kept, "
                     f"tail unchanged", exc_info=True)


async def _intent_vocab_hook(interaction_id: str, answer_id: str, db_pool: asyncpg.Pool) -> None:
    """Word credit into user_vocab_progress (Intent Vocab spec §10–11). Runs
    after every commit (complete OR incomplete, any cycle goal), independent of
    the notion-step hook, on its own connection; any failure is logged and the
    commit stands."""
    try:
        async with db_pool.acquire() as conn:
            await on_commit_credit_words(conn, interaction_id, answer_id)
    except Exception:
        logger.error(f"intent-vocab hook failed for {interaction_id} — commit kept, "
                     f"words not credited", exc_info=True)


async def _notion_growth_hook(interaction_id: str, answer_id: str, db_pool: asyncpg.Pool) -> None:
    """Story/intent cycles: +score for learning notions linked to a correct
    answer, owned at 100 (Cycle Goal Decision spec §3, G1). Runs after
    _intent_vocab_hook, complete OR incomplete; own connection, one
    transaction, idempotent via session_interaction.notion_credited; any
    failure is logged and the commit stands."""
    try:
        async with db_pool.acquire() as conn:
            await on_commit_grow_notions(conn, interaction_id, answer_id)
    except Exception:
        logger.error(f"notion-growth hook failed for {interaction_id} — commit kept, "
                     f"notions not credited", exc_info=True)


async def _intent_replan_hook(interaction_id: str, answer_id: str, db_pool: asyncpg.Pool) -> None:
    """Intent cycles: pack ratios/state + tail re-plan (Intent Vocab spec §6.6).
    Runs AFTER _intent_vocab_hook so it sees this answer's word credit; after
    every commit (complete OR incomplete), on its own connection; any failure
    is logged and the commit stands."""
    try:
        async with db_pool.acquire() as conn:
            await on_intent_interaction_committed(conn, interaction_id, answer_id)
    except Exception:
        logger.error(f"intent re-plan hook failed for {interaction_id} — commit kept, "
                     f"tail unchanged", exc_info=True)


async def _story_replan_hook(interaction_id: str, answer_id: str, db_pool: asyncpg.Pool) -> None:
    """Story cycles: tail re-plan from the cycle's story_pool snapshot, the
    committed answer's follow-ups first (Story Cycle spec §3.3). No-op for a
    legacy-built story cycle (story_pool NULL). Runs AFTER _intent_vocab_hook
    so values see this answer's word credit; own connection; any failure is
    logged and the commit stands."""
    try:
        async with db_pool.acquire() as conn:
            await on_story_interaction_committed(conn, interaction_id, answer_id)
    except Exception:
        logger.error(f"story re-plan hook failed for {interaction_id} — commit kept, "
                     f"tail unchanged", exc_info=True)


async def _commit_recap(interaction_id: str, db_pool: asyncpg.Pool) -> Dict:
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT si.interaction_score, si.attempts_count,
                   sc.completed_interactions,
                   sa.similarity_score, sa.matched_answer_id, sa.answer_mode_used,
                   sa.verdict
            FROM session_interaction si
            JOIN session_cycle sc ON si.cycle_id = sc.id
            LEFT JOIN session_answer sa ON si.final_answer_id = sa.id
            WHERE si.id = $1
        """, interaction_id)

    mode = row["answer_mode_used"]
    similarity = float(row["similarity_score"] or 0)
    # Prefer the verdict evaluate persisted — re-deriving it here drifted from
    # what the learner was told (borrowed distractors recapped as "correct";
    # voice recapped on similarity bands while evaluate used answer_type).
    # The old derivations remain as a fallback for rows written before the column.
    persisted = row["verdict"]
    if persisted:
        verdict = persisted
    elif mode == "voice":
        verdict = _voice_verdict(similarity)
    else:
        verdict = "correct" if row["matched_answer_id"] is not None else "incorrect"

    return {
        "interaction_id": interaction_id,
        "interaction_score": row["interaction_score"] or 0,
        "verdict": verdict,
        "matched_answer_id": row["matched_answer_id"],
        "attempts_count": row["attempts_count"] or 0,
        "completed_interactions": row["completed_interactions"] or 0,
        "total_interactions": 7,
        "interaction_complete": True,
    }


# ============================================================================
# ADVANCE
# ============================================================================

async def advance_after_interaction(interaction_id: str, user_id: str, db_pool: asyncpg.Pool) -> Dict:
    """Advance after a committed interaction: next interaction, or open next
    cycle, or complete session. Idempotent guards prevent double-advance."""
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT si.cycle_id, si.interaction_number, si.session_id,
                   s.session_level, s.session_boredom, s.session_mood
            FROM session_interaction si
            JOIN session s ON si.session_id = s.id
            WHERE si.id = $1
        """, interaction_id)
    if not row:
        raise ValueError(f"Interaction not found: {interaction_id}")

    cycle_id = row["cycle_id"]
    interaction_number = row["interaction_number"]
    session_id = row["session_id"]
    session_level = row["session_level"]
    session_boredom = float(row["session_boredom"] or 0)
    session_mood = row["session_mood"]

    base = {
        "cycle_complete": False,
        "already_advanced": False,
        "next_interaction_id": None,
        "next_brain_interaction_id": None,
        "interaction_number": None,
        "next_cycle": None,
        "cycle_summary": None,
        "session_complete": False,
        "session_summary": None,
    }

    cycle_complete = await interaction_service.check_cycle_complete(cycle_id, db_pool)

    if not cycle_complete:
        async with db_pool.acquire() as conn:
            existing_next = await conn.fetchrow("""
                SELECT id, brain_interaction_id, interaction_number
                FROM session_interaction
                WHERE cycle_id = $1 AND interaction_number = $2
            """, cycle_id, interaction_number + 1)
        if existing_next:
            base.update({
                "next_interaction_id": existing_next["id"],
                "next_brain_interaction_id": existing_next["brain_interaction_id"],
                "interaction_number": existing_next["interaction_number"],
            })
            return base

        async with db_pool.acquire() as conn:
            pool_ids = await conn.fetchval(
                "SELECT candidate_pool_ids FROM session_cycle WHERE id = $1", cycle_id)
        if not pool_ids or len(pool_ids) < 7:
            logger.error(f"Cycle {cycle_id} has no candidate pool "
                         f"(size={len(pool_ids) if pool_ids else 0}). Cannot advance.")
            return base

        # Stamp the presentation decision onto the next interaction row.
        async with db_pool.acquire() as conn:
            cycle_goal = await conn.fetchval(
                "SELECT cycle_goal FROM session_cycle WHERE id = $1", cycle_id)
        # The row about to be created is ordered_ids[next_number - 1] in
        # advance_to_next_interaction, i.e. pool_ids[interaction_number].
        next_brain_interaction_id = (
            pool_ids[interaction_number] if interaction_number < len(pool_ids) else None)
        answer_mode, button_purpose = await resolve_mode_and_purpose(
            db_pool, user_id, cycle_goal, brain_interaction_id=next_brain_interaction_id)

        advance_result = await advance_to_next_interaction(
            cycle_id=cycle_id,
            session_id=session_id,
            current_interaction_number=interaction_number,
            ordered_interaction_ids=list(pool_ids),
            db_pool=db_pool,
            answer_mode=answer_mode,
            button_purpose=button_purpose,
        )
        if not advance_result.get("cycle_complete"):
            base.update({
                "next_interaction_id": advance_result["next_interaction_id"],
                "next_brain_interaction_id": advance_result["brain_interaction_id"],
                "interaction_number": advance_result["interaction_number"],
                "answer_mode": answer_mode,
                "button_purpose": button_purpose,
            })
        return base

    base["cycle_complete"] = True

    async with db_pool.acquire() as conn:
        cycle_status = await conn.fetchval(
            "SELECT status FROM session_cycle WHERE id = $1", cycle_id)
    if cycle_status == "completed":
        # Guard A + gap 1: an earlier advance completed this cycle. Either it
        # failed before the next cycle existed (open it now), or the next
        # cycle is already open (return it — double tap / lost response).
        # already_advanced=True only when the session/cycles are truly done.
        async with db_pool.acquire() as conn:
            srow = await conn.fetchrow(
                "SELECT status, completed_cycles FROM session WHERE id = $1", session_id)
            cycles = await conn.fetch(
                "SELECT cycle_number, status FROM session_cycle WHERE session_id = $1", session_id)
        action, n = retry_action(
            srow["completed_cycles"] if srow else None,
            {r["cycle_number"]: r["status"] for r in cycles},
            srow["status"] if srow else None)
        if action == OPEN:
            logger.warning(f"advance: cycle {cycle_id} completed but session {session_id} has no "
                           f"cycle {n} — opening it now (retry recovery)")
            await _open_next_cycle_or_end(
                base, session_id, user_id, n, session_level, session_boredom,
                session_mood, db_pool)
            return base
        if action == EXISTING:
            existing = await load_existing_cycle(db_pool, session_id, n)
            if existing is not None:
                logger.info(f"advance: cycle {cycle_id} already completed — returning the "
                            f"already-open cycle {n} ({existing['cycle_id']})")
                base["next_cycle"] = _next_cycle_payload(existing)
                return base
            logger.error(f"advance: cycle {n} of session {session_id} is active but has no "
                         f"interaction — already_advanced")
        logger.info(f"advance: cycle {cycle_id} already completed — already_advanced")
        base["already_advanced"] = True
        if action == SESSION_DONE:
            # Session already completed (normal end, or guard B): give the
            # client the same session_complete + summary it would have got.
            await _session_summary_into(base, session_id, db_pool)
        return base

    cycle_result = await cycle_completion_complete(
        cycle_id=cycle_id, session_id=session_id, db_pool=db_pool)
    base["cycle_summary"] = {
        "cycle_id": cycle_result["cycle_id"],
        "cycle_score": cycle_result["cycle_score"],
        "cycle_rate": cycle_result["cycle_rate"],
        "average_interaction_score": cycle_result["average_interaction_score"],
        "completed_interactions": cycle_result["completed_interactions"],
        "total_duration_seconds": cycle_result["total_duration_seconds"],
    }

    async with db_pool.acquire() as conn:
        completed_cycles = await conn.fetchval(
            "SELECT completed_cycles FROM session WHERE id = $1", session_id)

    if completed_cycles < 3:
        await _open_next_cycle_or_end(
            base, session_id, user_id, completed_cycles + 1, session_level,
            session_boredom, session_mood, db_pool)
    else:
        await _complete_session_into(base, session_id, db_pool)

    return base


async def _open_next_cycle(session_id: str, user_id: str, next_cycle_number: int,
                           session_level, session_boredom: float, session_mood,
                           db_pool: asyncpg.Pool) -> Dict:
    """Compute the next cycle's level/boredom/goal and start it. Returns the
    `next_cycle` payload. Raises whatever start_new_cycle raises."""
    next_dynamic_level = await calculate_cycle_level(
        session_id, next_cycle_number, session_level, db_pool)
    next_cycle_boredom = await calculate_cycle_boredom(
        session_id, next_cycle_number, session_boredom, db_pool)
    next_cycle_goal = await calculate_cycle_goal(
        session_id, next_cycle_number, db_pool)
    next_cycle_level = resolve_cycle_level(
        next_cycle_goal, next_cycle_number, next_dynamic_level, session_level)

    next_context = await SessionContext.load(user_id, db_pool)
    next_cycle_result = await start_new_cycle(
        session_id=session_id,
        context=next_context,
        cycle_number=next_cycle_number,
        cycle_goal=next_cycle_goal,
        cycle_boredom=next_cycle_boredom,
        cycle_level=next_cycle_level,
        interaction_user_level=next_cycle_level,
        session_mood=session_mood,
        db_pool=db_pool,
        fallback_cycle_level=next_dynamic_level if next_cycle_goal in ("notion", "intent") else None,
    )
    return _next_cycle_payload(next_cycle_result, next_cycle_number, float(next_cycle_boredom))


def _next_cycle_payload(result: Dict, cycle_number: Optional[int] = None,
                        cycle_boredom: Optional[float] = None) -> Dict:
    """`next_cycle` payload from a start_new_cycle-shaped dict (a new cycle,
    or an existing one from load_existing_cycle)."""
    return {
        "cycle_id": result["cycle_id"],
        "cycle_number": cycle_number if cycle_number is not None else result["cycle_number"],
        "subtopic_id": result["subtopic_id"],
        # Effective goal (may be 'story' after a notion/intent fallback).
        "cycle_goal": result["cycle_goal"],
        # Effective level (the dynamic one after a notion fallback).
        "cycle_level": result["cycle_level"],
        "cycle_boredom": float(cycle_boredom if cycle_boredom is not None
                               else result.get("cycle_boredom") or 0),
        # The interaction to play now: the first of a new cycle, the CURRENT
        # one of an existing cycle.
        "first_interaction_id": result["first_interaction_id"],
        "first_brain_interaction_id": result.get("first_brain_interaction_id")
                                      or result["ordered_interactions"][0],
        "answer_mode": result["answer_mode"],
        "button_purpose": result["button_purpose"],
    }


async def _open_next_cycle_or_end(base: Dict, session_id: str, user_id: str,
                                  next_cycle_number: int, session_level,
                                  session_boredom: float, session_mood,
                                  db_pool: asyncpg.Pool) -> None:
    """Guard B: no content for any cycle (InsufficientInteractionsError) →
    end the session cleanly instead of leaving it without a cycle. Any other
    exception propagates (guard A recovers on the client's retry)."""
    try:
        base["next_cycle"] = await _open_next_cycle(
            session_id, user_id, next_cycle_number, session_level,
            session_boredom, session_mood, db_pool)
    except InsufficientInteractionsError as e:
        logger.error(f"story content gap: no cycle could be opened — session ended early "
                     f"(session={session_id}, user={user_id}, cycle_number={next_cycle_number}): {e}")
        await _complete_session_into(base, session_id, db_pool)


async def _complete_session_into(base: Dict, session_id: str, db_pool: asyncpg.Pool) -> None:
    await session_service.complete_session(session_id, db_pool)
    await _session_summary_into(base, session_id, db_pool)


async def _session_summary_into(base: Dict, session_id: str, db_pool: asyncpg.Pool) -> None:
    """READ-ONLY: session_complete=True + the normal session summary from the
    session row. Completes nothing (used as-is for a retried advance on an
    already-completed session)."""
    base["session_complete"] = True
    async with db_pool.acquire() as conn:
        cs = await conn.fetchrow("""
            SELECT id, status, completed_cycles, total_score,
                   average_score_per_interaction, total_duration_seconds, completed_at
            FROM session WHERE id = $1
        """, session_id)
    base["session_summary"] = {
        "session_id": cs["id"],
        "status": cs["status"],
        "completed_cycles": cs["completed_cycles"],
        "total_score": cs["total_score"],
        "average_score_per_interaction": (
            float(cs["average_score_per_interaction"])
            if cs["average_score_per_interaction"] is not None else None
        ),
        "total_duration_seconds": cs["total_duration_seconds"],
        "completed_at": cs["completed_at"].isoformat() if cs["completed_at"] else None,
    }
