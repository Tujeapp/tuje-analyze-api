import os
import httpx
from fastapi import APIRouter, HTTPException, BackgroundTasks
import asyncpg
from pydantic import BaseModel, validator
from datetime import datetime
from decimal import Decimal
from typing import List, Optional, Dict, Any
import time
import logging
from contextlib import asynccontextmanager

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Load env vars
DATABASE_URL = os.getenv("DATABASE_URL")
AIRTABLE_API_KEY = os.getenv("AIRTABLE_API_KEY")
AIRTABLE_BASE_ID = os.getenv("AIRTABLE_BASE_ID")

# Safety checks
for var_name, var_value in [("DATABASE_URL", DATABASE_URL), ("AIRTABLE_API_KEY", AIRTABLE_API_KEY), ("AIRTABLE_BASE_ID", AIRTABLE_BASE_ID)]:
    if not var_value:
        raise RuntimeError(f"Missing required environment variable: {var_name}")

# Setup router
router = APIRouter()

# Airtable config
AIRTABLE_BASE_URL = f"https://api.airtable.com/v0/{AIRTABLE_BASE_ID}"
HEADERS = {
    "Authorization": f"Bearer {AIRTABLE_API_KEY}",
    "Content-Type": "application/json"
}

# Connection pool for better performance
class DatabasePool:
    def __init__(self):
        self._pool = None
    
    async def get_pool(self):
        if self._pool is None:
            self._pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
        return self._pool
    
    @asynccontextmanager
    async def get_connection(self):
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            yield conn

# Global pool instance
db_pool = DatabasePool()

# Enhanced Pydantic Models with validation
class BaseEntry(BaseModel):
    id: str
    airtableRecordId: str
    lastModifiedTimeRef: Optional[int] = None
    createdAt: int
    live: bool = True
    
    @validator('id')
    def validate_id(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('ID cannot be empty')
        return v.strip()
    
    @validator('lastModifiedTimeRef', 'createdAt')
    def validate_timestamps(cls, v):
        if v is None:
            return v
        if v <= 0:
            raise ValueError('Timestamp must be positive')
        # Check if timestamp is reasonable (allow 5 years range)
        current_time = int(datetime.now().timestamp() * 1000)
        five_years_ms = 5 * 365 * 24 * 60 * 60 * 1000
        if abs(v - current_time) > five_years_ms:
            raise ValueError('Timestamp seems unrealistic')
        return v

class AnswerEntry(BaseEntry):
    # Strict (required, non-empty)
    transcriptionFr: str
    transcriptionEn: str
    transcriptionAdjusted: str
    answerOptimumLevel: int

    # Lenient (optional, never raise on None)
    # transcriptionPhonetic sits HERE, not beside transcriptionAdjusted above,
    # despite the shared prefix: it is optional, and grouping it with the strict
    # transcriptions would imply a strictness it does not have. It is
    # deliberately absent from validate_required_text_fields.
    transcriptionPhonetic: Optional[str] = None
    timerSeconds: Optional[float] = None
    isButton: Optional[bool] = None
    audioNormalUrl: Optional[str] = None
    audioSlowUrl: Optional[str] = None
    imageUrl: Optional[str] = None
    mistakeIds: Optional[List[str]] = None
    vocabIds: Optional[List[str]] = None
    attributeIds: Optional[List[str]] = None
    matchedNotionIds: Optional[List[str]] = None
    archived: Optional[bool] = False

    @validator('transcriptionFr', 'transcriptionEn', 'transcriptionAdjusted')
    def validate_required_text_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Required text fields cannot be empty')
        return v.strip()

    @validator('mistakeIds', 'vocabIds', 'attributeIds', 'matchedNotionIds')
    def validate_optional_arrays(cls, v):
        # Allow None or empty arrays
        if v is None:
            return []
        if not isinstance(v, list):
            return []
        # Filter out None/empty values
        return [str(item).strip() for item in v if item and str(item).strip()]

class BonusMalusEntry(BaseEntry):
    nameFr: str
    nameEn: str
    description: str
    levelFrom: int
    levelTo: int
    bonusMalusType: str
    ruleCode: str
    value: int

    # Lenient (optional, never raise on None)
    # priority was `priority: int`. Relaxed because the column carries a
    # sensible DEFAULT and the Airtable ContentStatus formula does not gate on
    # it — keeping Pydantic strict recreated the layer disagreement fixed on
    # Notion, where a record could read Done in Airtable and then 422 on sync.
    priority: Optional[int] = 100
    conditions: Optional[str] = None
    scope: Optional[str] = "interaction"
    archived: Optional[bool] = False

    @validator('nameFr', 'nameEn', 'description')
    def validate_text_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Text fields cannot be empty')
        return v.strip()
    
    @validator('levelFrom', 'levelTo')
    def validate_level_fields(cls, v):
        if v < 0 or v > 999:
            raise ValueError('Level must be between 0 and 999')
        return v
    
    @validator('levelTo')
    def validate_level_range(cls, v, values):
        if 'levelFrom' in values and v < values['levelFrom']:
            raise ValueError('levelTo must be greater than or equal to levelFrom')
        return v
    
    @validator('bonusMalusType')
    def validate_bonus_malus_type(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Bonus/Malus type cannot be empty')
        
        v_lower = v.strip().lower()
        if v_lower not in ['bonus', 'malus']:
            raise ValueError('Type must be "bonus" or "malus"')
        
        return v_lower
    
    @validator('ruleCode')
    def validate_rule_code(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Rule code cannot be empty')

        # CASE-PRESERVING. This used to `.lower()` the value, which silently
        # broke every rule synced from Airtable: bonus_malus_engine._HANDLERS is
        # keyed on uppercase ("ATTEMPT_COUNT") and looked up with a plain
        # exact-match `.get()`, so a rule authored as ATTEMPT_COUNT was stored
        # as attempt_count, matched nothing, and was skipped.
        #
        # Not uppercased either: session_management/bonus_malus_service.py
        # matches lowercase codes ("streak_bonus", "hint_malus"), so the two
        # consumers disagree and there is no canonical case to impose.
        # rule_code has no CHECK constraint to anchor one. Preserve what the
        # author typed and let the consumers match it.
        import re
        if not re.match(r'^[A-Za-z0-9_]+$', v.strip()):
            raise ValueError('Rule code must be alphanumeric with underscores only')

        return v.strip()

    @validator('priority')
    def default_priority(cls, v):
        # The Postgres DEFAULT 100 only fires on INSERT. This sync UPSERTs and
        # priority is in the columns list, so a payload carrying null would
        # write NULL and override the default.
        if v is None:
            return 100
        return v

    @validator('scope')
    def default_scope(cls, v):
        # The Postgres DEFAULT 'interaction' only fires on INSERT, and the
        # scope CHECK does NOT reject NULL — `NULL = ANY(...)` is NULL, and a
        # CHECK passes unless it evaluates to FALSE. Verified against the live
        # DB: a null scope inserts silently. So this validator is the only
        # thing standing between a blank Airtable cell and a NULL scope.
        #
        # No membership check here: the CHECK constraint and the Airtable
        # single-select are the backstops. Hardcoding the allowed values would
        # mean a code change every time an option is added.
        if v is None:
            return "interaction"
        return v

class HintEntry(BaseEntry):
    """Hint — REPLACED schema.

    The old proficiency-range concept (value / description / levelFrom /
    levelTo) was dropped and an unrelated 20-column schema built in its place.
    Those four fields and their validators are gone with the columns: the
    previous config already failed at the INSERT with UndefinedColumnError on
    "value", so there was no working sync to preserve.
    """

    # Strict (required, non-empty) — these are what the Airtable ContentStatus
    # formula gates on, so Pydantic and Airtable agree about what "Done" means.
    name: str
    button: str
    hintLevel: int
    mediaKind: str

    # Lenient (optional, never raise on None)
    usage: Optional[str] = None
    type: Optional[str] = None
    textEn: Optional[str] = None
    textFr: Optional[str] = None
    textPhonetic: Optional[str] = None
    # media_url is wired but not yet authored — the Cloudinary pipeline for
    # hints does not exist. The column stays empty until it does.
    mediaUrl: Optional[str] = None
    appliesToTier: Optional[int] = None
    bonusMalusIds: Optional[List[str]] = None
    mistakeIds: Optional[List[str]] = None
    feedbackIds: Optional[List[str]] = None
    archived: Optional[bool] = False

    # NO membership checks on button / type / usage / mediaKind. The backend
    # never hardcodes those values — it filters structurally on button +
    # hint_level + live. Airtable single-selects constrain them upstream.
    @validator('name', 'button', 'mediaKind')
    def validate_required_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Required fields cannot be empty')
        return v.strip()

    @validator('bonusMalusIds', 'mistakeIds', 'feedbackIds')
    def validate_optional_arrays(cls, v):
        # Allow None or empty arrays
        if v is None:
            return []
        if not isinstance(v, list):
            return []
        # Filter out None/empty values
        return [str(item).strip() for item in v if item and str(item).strip()]

from typing import List

class InteractionTypeEntry(BaseEntry):
    name: str
    boredom: float
    description: str
    sessionMoodIds: List[str]
    answerMode: Optional[str] = "voice"
    
    @validator('name', 'description')
    def validate_text_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Text fields cannot be empty')
        return v.strip()
    
    @validator('boredom')
    def validate_boredom(cls, v):
        if v is None:
            raise ValueError('Boredom cannot be None')
        if v < 0.0 or v > 1.0:
            raise ValueError('Boredom must be between 0.0 and 1.0')
        return round(v, 2)
    
    @validator('sessionMoodIds')
    def validate_session_mood_ids(cls, v):
        if not v or not isinstance(v, list):
            raise ValueError('Session mood IDs must be a list')
        
        # Clean and validate
        cleaned = [str(mood_id).strip() for mood_id in v if mood_id and str(mood_id).strip()]
        
        if len(cleaned) == 0:
            raise ValueError('At least one session mood ID is required')
        
        return cleaned

class CombinationEntry(BaseEntry):
    name: str
    boredom: float      # ✅ Added - decimal number 0.00 to 1.00
    subtopic: str       # Single select: "seen" or "new"
    transcription: str  # Single select: "seen" or "new"
    intent: str         # Single select: "seen" or "new"
    
    @validator('name')
    def validate_name(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Name cannot be empty')
        return v.strip()
    
    @validator('boredom')  # ✅ Added validator
    def validate_boredom(cls, v):
        if v is None:
            raise ValueError('Boredom cannot be None')
        if v < 0.0 or v > 1.0:
            raise ValueError('Boredom must be between 0.0 and 1.0')
        return round(v, 2)  # Round to 2 decimal places
    
    @validator('subtopic', 'transcription', 'intent')
    def validate_status_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Status field cannot be empty')
        
        allowed_values = ['seen', 'new']
        value_lower = v.strip().lower()
        
        if value_lower not in allowed_values:
            raise ValueError(f'Status must be one of: {", ".join(allowed_values)}')
        
        return value_lower

class SessionMoodEntry(BaseEntry):
    name: str
    description: str
    
    @validator('name', 'description')
    def validate_text_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Text fields cannot be empty')
        return v.strip()

from typing import List, Optional

class InteractionEntry(BaseEntry):
    transcriptionFr: str
    transcriptionEn: str
    transcriptionPhonetic: Optional[str] = None
    intents: Optional[List[str]] = None
    subtopicId: Optional[str] = None
    expectedEntitiesIds: Optional[List[str]] = None
    expectedVocabIds: Optional[List[str]] = None
    expectedNotionIds: Optional[List[str]] = None
    interactionNotion: Optional[List[str]] = None
    interactionVocabIds: Optional[List[str]] = None
    hintIds: Optional[List[str]] = None
    interactionAttributeIds: Optional[List[str]] = None
    expectedAttributeIds: Optional[List[str]] = None
    variantIds: Optional[List[str]] = None
    followUpIds: Optional[List[str]] = None
    # Deliberately [] (NOT None like the arrays above): the validator does not
    # run on omitted keys, and brain_interaction.notion_step_ids is NOT NULL
    # (default '{}'). With = None, a payload without notionStepIds would write
    # NULL and fail the whole Interaction sync. Do not "fix" back to None.
    notionStepIds: Optional[List[str]] = []
    interactionTypeId: Optional[str] = None
    interactionOptimumLevel: Optional[int] = None
    levelFrom: Optional[int] = None
    boredom: Optional[float] = None
    videoUrl: Optional[str] = None
    videoPosterUrl: Optional[str] = None
    speak: Optional[bool] = False
    selectionMode: Optional[str] = "single"
    entryPoint: Optional[bool] = None
    entryPointType: Optional[str] = None
    archived: Optional[bool] = False

    @validator('transcriptionFr', 'transcriptionEn')
    def validate_transcriptions(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Transcription fields cannot be empty')
        return v.strip()
    
    @validator('boredom')
    def validate_boredom(cls, v):
        if v is not None:
            if v < 0.0 or v > 1.0:
                raise ValueError('Boredom must be between 0.0 and 1.0')
            return round(v, 2)  # Round to 2 decimal places
        return v
    
    @validator('interactionOptimumLevel')
    def validate_interaction_optimum_level(cls, v):
        if v is not None:
            if not isinstance(v, int) and not isinstance(v, float):
                raise ValueError('Interaction optimum level must be a number')
            
            v_int = int(v)  # Convert to integer
            
            if v_int < 0 or v_int > 500:
                raise ValueError('Interaction optimum level must be between 0 and 500')
            
            return v_int  # Return as integer
        return v
    
    @validator('hintIds', 'expectedEntitiesIds', 'expectedVocabIds',
               'expectedNotionIds', 'interactionNotion', 'interactionVocabIds', 'intents',
               'interactionAttributeIds', 'expectedAttributeIds',
               'variantIds', 'followUpIds', 'notionStepIds')
    def validate_optional_arrays(cls, v):
        # Allow None or empty arrays
        if v is None:
            return []
        if not isinstance(v, list):
            return []
        # Filter out None/empty values
        return [str(item).strip() for item in v if item and str(item).strip()]

class MistakeEntry(BaseEntry):
    """Pydantic model for Mistake table sync"""
    nameFr: str
    nameEn: str
    descriptionFr: str
    descriptionEn: str
    type: str  # Single select value
    ruleCode: str
    conditions: str
    archived: Optional[bool] = False

    @validator('nameFr', 'nameEn')
    def validate_name_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Name fields cannot be empty')
        if len(v) > 255:
            raise ValueError('Name fields cannot exceed 255 characters')
        return v.strip()

    @validator('descriptionFr', 'descriptionEn', 'type', 'conditions')
    def validate_required_text_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Required text fields cannot be empty')
        return v.strip()

    @validator('ruleCode')
    def validate_rule_code(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Rule code cannot be empty')
        if len(v) > 255:
            raise ValueError('Rule code cannot exceed 255 characters')
        return v.strip()

class AttributeEntry(BaseEntry):
    # Strict (required, non-empty strings)
    nameFr: str
    nameEn: str
    category: str

    # Lenient (Optional)
    descriptionFr: Optional[str] = None
    descriptionEn: Optional[str] = None
    archived: Optional[bool] = False
    important: Optional[bool] = False

    @validator('nameFr', 'nameEn', 'category')
    def validate_required_names(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Required fields cannot be empty')
        if len(v) > 255:
            raise ValueError('Required field too long (max 255 chars)')
        return v.strip()

class AttributeMistakeEntry(BaseEntry):
    # Strict (required, non-empty strings)
    mistakeId: str
    vocabMatchedId: str
    attributeExpectedId: str
    attributeMatchedId: str

    # Lenient (system-wide)
    hintIds: Optional[List[str]] = None
    archived: Optional[bool] = False

    @validator('mistakeId', 'vocabMatchedId', 'attributeExpectedId', 'attributeMatchedId')
    def validate_required_ids(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Required fields cannot be empty')
        return v.strip()

    @validator('hintIds')
    def validate_optional_arrays(cls, v):
        # Allow None or empty arrays
        if v is None:
            return []
        if not isinstance(v, list):
            return []
        # Filter out None/empty values
        return [str(item).strip() for item in v if item and str(item).strip()]

class InterestEntry(BaseEntry):
    name: str
    subtopicsIds: List[str]  # Array of subtopic IDs
    
    @validator('name')
    def validate_name(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Name cannot be empty')
        return v.strip()
    
    @validator('subtopicsIds')
    def validate_subtopics_ids(cls, v):
        if not v or not isinstance(v, list):
            raise ValueError('Subtopics IDs must be a list')
        
        # Clean and validate
        cleaned = [str(subtopic_id).strip() for subtopic_id in v if subtopic_id and str(subtopic_id).strip()]
        
        if len(cleaned) == 0:
            raise ValueError('At least one subtopic ID is required')
        
        return cleaned

class NotionEntry(BaseEntry):
    nameFr: str
    nameEn: str
    rank: int
    score: float
    levelFrom: int
    levelOwned: int
    weightiness: float

    # Lenient (optional, never raise on None)
    # description is NOT gated by the Airtable ContentStatus formula, unlike the
    # five numerics. Keeping Pydantic strict here let a record read Done in
    # Airtable and then 422 on sync — the two layers disagreeing. The numerics
    # stay strict because the formula gates them too, so those layers agree.
    description: Optional[str] = None
    type: Optional[str] = None
    mistakeIds: Optional[List[str]] = None
    requiredNotionIds: Optional[List[str]] = None
    trickyVocabIds: Optional[List[str]] = None
    archived: Optional[bool] = False

    @validator('nameFr', 'nameEn')
    def validate_text_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Text fields cannot be empty')
        return v.strip()
    
    @validator('rank', 'levelFrom', 'levelOwned')
    def validate_numeric_fields(cls, v):
        if v < 0:
            raise ValueError('Numeric fields must be non-negative')
        return v
    
    @validator('score')
    def validate_score(cls, v):
        if v < 0:
            raise ValueError('Score must be non-negative')
        return v
    
    @validator('weightiness')
    def validate_weightiness(cls, v):
        if v is None:
            raise ValueError('Weightiness cannot be None')
        if v < 0.0 or v > 1.0:
            raise ValueError('Weightiness must be between 0.0 and 1.0')
        return round(v, 2)

    @validator('mistakeIds', 'requiredNotionIds', 'trickyVocabIds')
    def validate_optional_arrays(cls, v):
        # Allow None or empty arrays
        if v is None:
            return []
        if not isinstance(v, list):
            return []
        # Filter out None/empty values
        return [str(item).strip() for item in v if item and str(item).strip()]

class NotionStepEntry(BaseEntry):
    # Strict — what ContentStatus gates and the engine needs
    notionId: str
    rank: int
    purpose: str

    # Lenient
    # purpose values are NOT validated here: notion_steps/rules.py (PURPOSES +
    # normalize_purpose) is the authority; the Airtable single-select constrains
    # them upstream.
    name: Optional[str] = None
    notionRank: Optional[int] = None
    archived: Optional[bool] = False

    @validator('notionId', 'purpose')
    def validate_required_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Required fields cannot be empty')
        return v.strip()

class VocabEntry(BaseEntry):
    # All optional/lenient — Airtable ContentStatus formulas + IsTest enforce strictness
    transcriptionFr: Optional[str] = None
    transcriptionEn: Optional[str] = None
    transcriptionAdjusted: Optional[str] = None
    entityTypeId: Optional[str] = None
    entityPriority: Optional[int] = None
    expectedNotionIds: Optional[List[str]] = None
    expectedIntentIds: Optional[List[str]] = None
    description: Optional[str] = None
    examples: Optional[str] = None
    gender: Optional[List[str]] = None
    plural: Optional[List[str]] = None
    audioNormalUrl: Optional[str] = None
    audioSlowUrl: Optional[str] = None
    imageUrl: Optional[str] = None
    mistakeIds: Optional[List[str]] = None
    groupVocabIds: Optional[List[str]] = None
    matchedReferralVocabIds: Optional[List[str]] = None
    attributeIds: Optional[List[str]] = None
    pairingAttributeIds: Optional[List[str]] = None
    commonness: Optional[float] = 0.5
    levelFrom: Optional[int] = None
    levelOwn: Optional[int] = None
    archived: Optional[bool] = False

    @validator('entityTypeId')
    def clean_entity_type_id(cls, v):
        """Clean entity type ID - handle empty strings"""
        if v is not None:
            v = str(v).strip()
            if len(v) == 0:
                return None
        return v

    @validator('commonness')
    def default_commonness(cls, v):
        # The Postgres DEFAULT 0.5 only fires on INSERT. This sync UPSERTs and
        # commonness is in the columns list, so a payload carrying null would
        # write NULL and override the default. The realization engine ranks
        # candidates on this value, so NULL is harmful.
        if v is None:
            return 0.5
        return v

    @validator('mistakeIds', 'groupVocabIds', 'matchedReferralVocabIds',
               'gender', 'plural', 'expectedIntentIds', 'expectedNotionIds', 'attributeIds',
               'pairingAttributeIds')
    def validate_optional_arrays(cls, v):
        # Allow None or empty arrays
        if v is None:
            return []
        if not isinstance(v, list):
            return []
        # Filter out None/empty values
        return [str(item).strip() for item in v if item and str(item).strip()]

class IntentEntry(BaseEntry):
    # Strict — the Airtable ContentStatus formula gates Name only.
    #
    # NOTE: there is deliberately no validate_name here, so name='' passes
    # while ContentStatus treats Name as gated. That is the same layer
    # disagreement in the opposite direction — Pydantic looser than the
    # formula rather than stricter. Left alone on purpose: fixing it would be
    # a tightening, not one of the relaxations this pass is making, and all
    # rows are currently clean.
    name: str

    # Lenient (optional, never raise on None)
    # description is NOT gated by ContentStatus, and the column is nullable.
    # Keeping Pydantic strict left a record able to read Done in Airtable and
    # then 422 on sync — the disagreement corrected on Notion, BonusMalus and
    # Entity. With no validator on the field, an empty string already passed;
    # only absent-or-null raised.
    description: Optional[str] = None
    # levelFrom: lenient with no validator on purpose, matching Interaction,
    # Vocab and Subtopic; brain_intent.level_from is nullable. ContentStatus
    # DOES gate it in Airtable, so the layers disagree in the loose direction
    # here — same as name on this model.
    levelFrom: Optional[int] = None

    # Both 0.0-1.0, two decimals. Neither is gated by ContentStatus and
    # neither gets a defaulting validator: NULL is meaningful for both.
    #
    # masteryRatio: the proportion of the pack the user must know, weighted
    #   by brain_vocab.commonness. Empty = engine default 0.70
    #   (intent_vocab/rules.py). Set it only to make a pack stricter (0.85
    #   for an essential pack) or looser (0.60 for a big pack of rare
    #   words). Practical band is 0.50-0.90: above 0.90 a pack is almost
    #   never considered known, below 0.50 it is considered known too early.
    #   Bounds here are 0-1, not 0.50-0.90 -- the band is authoring
    #   guidance, not a constraint.
    #
    # weightiness: tie-break ordering only, among packs sharing the same
    #   level_from, higher first (intent_vocab/repository.py:142,
    #   ORDER BY level_from ASC, weightiness DESC NULLS LAST, id).
    #   1.00 = essential, 0.50 = useful, 0.20 = niche. Empty sorts after
    #   every filled value at the same level. 0-1 for consistency with
    #   brain_vocab.commonness; any scale would order the same.
    #
    # Decimal, not float: both columns are unconstrained NUMERIC, and a
    # Python float binds its full binary expansion (0.7 is stored as
    # 0.6999999999999999555910790149937383830547332763671875). A Decimal
    # binds as written.
    weightiness: Optional[Decimal] = None
    masteryRatio: Optional[Decimal] = None
    archived: Optional[bool] = False

    @validator('weightiness', 'masteryRatio')
    def validate_unit_decimal(cls, v):
        if v is None:
            return None
        if v < 0 or v > 1:
            raise ValueError('Must be between 0.0 and 1.0')
        return round(v, 2)

class UserGoalEntry(BaseEntry):
    """User goal — one of 6 motivations for learning French.
    Mirrors brain_user_goal. Used as a referent for initial session templates
    and user onboarding choices.
    """
    name: str

class SubtopicEntry(BaseEntry):
    nameFr: str
    nameEn: str
    descriptionFr: Optional[str] = None
    descriptionEn: Optional[str] = None
    boredom: Optional[float] = None
    videoCoverUrl: Optional[str] = None
    iconUrl: Optional[str] = None
    levelFrom: Optional[int] = None
    levelTo: Optional[int] = None
    # Topic is a single-select in Airtable; each option holds both languages
    # as "English | Français". The Airtable script splits on " | " and sends
    # the halves separately — stored as sent (whitespace-trimmed), no parsing here. Replaces the
    # old `topics` multi-select array (column dropped).
    topicEn: Optional[str] = None
    topicFr: Optional[str] = None
    userGoalIds: Optional[List[str]] = None
    matchedAsVariantIds: Optional[List[str]] = None
    archived: Optional[bool] = False

    @validator('nameFr', 'nameEn')
    def validate_required_text_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Text fields cannot be empty')
        return v.strip()

    @validator('descriptionFr', 'descriptionEn')
    def validate_optional_text_fields(cls, v):
        if v is None:
            return None
        v = v.strip()
        return v if v else None

    # The script splits on " | " and trims, so halves should arrive clean. But
    # an option authored as "English |Français" would leave a trailing space —
    # invisible in Airtable, visible in the app. Same shape as
    # validate_optional_text_fields above: strip, empty → None.
    @validator('topicEn', 'topicFr')
    def validate_optional_topic_fields(cls, v):
        if v is None:
            return None
        v = v.strip()
        return v if v else None

    @validator('boredom')
    def validate_boredom(cls, v):
        if v is None:
            return None
        if v < 0.0 or v > 1.0:
            raise ValueError('Boredom must be between 0.0 and 1.0')
        return round(v, 2)

    @validator('userGoalIds', 'matchedAsVariantIds')
    def validate_optional_arrays(cls, v):
        # Allow None or empty arrays
        if v is None:
            return []
        if not isinstance(v, list):
            return []
        # Filter out None/empty values
        return [str(item).strip() for item in v if item and str(item).strip()]

class InteractionAnswerEntry(BaseEntry):
    # Strict (required, non-empty)
    interactionId: str
    answerId: str
    answerType: str
    levelAnswerRate: int

    # Lenient (optional, never raise on None)
    mistakeIds: Optional[List[str]] = None
    allMatchedSameInteractionIds: Optional[List[str]] = None
    allMatchedFollowInteractionIds: Optional[List[str]] = None
    allMatchedBonusMalusIds: Optional[List[str]] = None
    feedbackIds: Optional[List[str]] = None
    hintIds: Optional[List[str]] = None
    answerTypicality: Optional[float] = 0.5
    neverAButton: Optional[bool] = False
    archived: Optional[bool] = False

    @validator('interactionId', 'answerId', 'answerType')
    def validate_required_core_fields(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Required fields cannot be empty')
        return v.strip()

    @validator('answerTypicality')
    def default_answer_typicality(cls, v):
        # The Postgres DEFAULT 0.5 only fires on INSERT. This sync UPSERTs and
        # answer_typicality is in the columns list, so a payload carrying null
        # would write NULL and override the default. The engine orders
        # distractor and borrow selection on this value, so NULL is harmful.
        if v is None:
            return 0.5
        return v

    @validator('neverAButton')
    def default_never_a_button(cls, v):
        # Airtable checkboxes return null when never touched. The Postgres
        # DEFAULT false only fires on INSERT, so on an UPSERT an explicit
        # null would write NULL. This is an exclusion flag, and a NULL row
        # is ambiguous to reads written as `never_a_button = false`.
        if v is None:
            return False
        return v

    @validator('mistakeIds', 'allMatchedSameInteractionIds', 'allMatchedFollowInteractionIds',
               'allMatchedBonusMalusIds', 'feedbackIds', 'hintIds')
    def validate_optional_arrays(cls, v):
        # Allow None or empty arrays
        if v is None:
            return []
        if not isinstance(v, list):
            return []
        # Filter out None/empty values
        return [str(item).strip() for item in v if item and str(item).strip()]

class InitialInteractionEntry(BaseEntry):
    """Initial session template slot — one row per (goal, level, position) combination.
    Each template = 7 rows sharing the same (goal, level), with position 1..7.
    """
    goalId: str
    userLevel: int
    position: int
    interactionId: str

class EntityEntry(BaseEntry):
    # Strict — the Airtable ContentStatus formula gates Name and Priority, so
    # these layers agree about what "Done" means.
    name: str
    priority: int  # numeric type in your schema

    # Lenient (optional, never raise on None)
    # description is NOT gated by ContentStatus, and the column is nullable.
    # Keeping Pydantic strict left a record able to read Done in Airtable and
    # then 422 on sync — the disagreement corrected on Notion. Narrower here
    # than there (description carries no validator, so an empty string already
    # passed; only absent-or-null raised), which makes it less likely to fire,
    # not less wrong.
    description: Optional[str] = None
    archived: Optional[bool] = False

    @validator('name')
    def validate_name(cls, v):
        if not v or len(v.strip()) == 0:
            raise ValueError('Entity name cannot be empty')
        return v.strip()
    
    @validator('priority')
    def validate_priority(cls, v):
        if v < 0 or v > 1000:  # Reasonable priority range
            raise ValueError('Priority must be between 0 and 1000')
        return v

# Generic sync configuration
SYNC_CONFIGS = {
    "answer": {
        "table_name": "brain_answer",
        "airtable_table": "Answer",
        "columns": ["id", "transcription_fr", "transcription_en", "transcription_adjusted",
                   "transcription_phonetic",
                   "answer_optimum_level", "image_url", "timer_seconds", "is_button",
                   "audio_normal_url", "audio_slow_url", "mistake_ids", "vocab_ids", "attribute_ids",
                   "matched_notion_ids",
                   "airtable_record_id", "created_at", "update_at", "live", "archived"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "interaction": {
        "table_name": "brain_interaction",
        "airtable_table": "Interaction",
        "columns": [
            "id", "transcription_fr", "transcription_en", "transcription_phonetic", "subtopic_id",
            "intents", "expected_entities_id", "expected_vocab_id",
            "expected_notion_id", "interaction_notion", "interaction_vocab_id",
            "hint_ids", "interaction_attribute_ids", "expected_attribute_ids",
            "variant_ids", "follow_up_ids", "notion_step_ids", "interaction_type_id",
            "interaction_optimum_level", "level_from", "boredom",
            "airtable_record_id",
            "created_at", "update_at", "live", "archived", "video_url", "video_poster_url", "speak", "selection_mode", "entry_point", "entry_point_type"
        ],
        # Per-lifecycle sync timestamp behavior: write the server time at sync
        # completion to LastContentSyncedAt, instead of the default
        # LastModifiedSaved with the incoming payload timestamp.
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "vocab": {
        "table_name": "brain_vocab",
        "airtable_table": "Vocab",
        "columns": ["id", "transcription_fr", "transcription_en", "transcription_adjusted",
                   "entity_type_id", "entity_priority", "expected_notion_id", "expected_intent_id",
                   "description", "examples", "gender", "plural",
                   "audio_normal_url", "audio_slow_url", "image_url",
                   "mistake_ids", "group_vocab_ids", "matched_referral_vocab_ids", "attribute_ids",
                   "pairing_attribute_ids", "commonness", "level_from", "level_own",
                   "airtable_record_id",
                   "created_at", "update_at", "live", "archived"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "intent": {
        "table_name": "brain_intent",
        "airtable_table": "Intent",
        "columns": ["id", "name", "description", "level_from", "weightiness", "mastery_ratio",
                   "airtable_record_id", "created_at", "update_at", "live", "archived"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "notion": {
        "table_name": "brain_notion",
        "airtable_table": "Notion",
        "columns": ["id", "name_fr", "name_en", "description", "rank", "live", "archived",
                   "score", "level_from", "level_owned", "weightiness",
                   "type", "mistake_ids", "required_notion_ids", "tricky_vocab_ids",
                   "airtable_record_id", 
                   "created_at", "update_at"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "notion_step": {
        "table_name": "brain_notion_step",
        "airtable_table": "Notion-Step",
        "columns": ["id", "name", "notion_id", "notion_rank", "rank", "purpose",
                   "live", "archived",
                   "airtable_record_id",
                   "created_at", "update_at"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "subtopic": {
        "table_name": "brain_subtopic",
        "airtable_table": "Subtopic",
        "columns": ["id", "name_fr", "name_en", "description_fr", "description_en", "boredom",
                   "video_cover_url", "icon_url",
                   "level_from", "level_to", "topic_en", "topic_fr", "user_goal_ids", "matched_as_variant_ids",
                   "airtable_record_id",
                   "created_at", "update_at", "live", "archived"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "interaction_answer": {
        "table_name": "brain_interaction_answer",
        "airtable_table": "Interaction-Answer",
        "columns": ["id", "interaction_id", "answer_id", "answer_type", "level_answer_rate",
                   "mistake_ids", "all_matched_same_interaction_ids",
                   "all_matched_follow_interaction_ids", "all_matched_bonus_malus_ids",
                   "feedback_ids", "hint_ids",
                   "answer_typicality", "never_a_button",
                   "airtable_record_id",
                   "created_at", "update_at", "live", "archived"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "initial_interaction": {
        "table_name": "brain_initial_session_template",
        "airtable_table": "Initial Interaction",
        # NOTE: "update_at" is the framework's standard column naming across all
        # synced entities (inherited typo — semantically means "updated_at").
        # Preserved for consistency with the 15 other brain_* tables.
        "columns": ["id", "goal_id", "user_level", "position", "interaction_id",
                   "airtable_record_id",
                   "created_at", "update_at", "live"]
    },
    "entity": {
        "table_name": "brain_entity",
        "airtable_table": "Entity",
        "columns": ["id", "name", "description", "priority",
                   "created_at", "update_at", "airtable_record_id",
                   "live", "archived"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "mistake": {
        "table_name": "brain_mistake",
        "airtable_table": "Mistake",
        "columns": [
            "id", "name_fr", "name_en", 
            "description_fr", "description_en",
            "type", "rule_code", "conditions",
            "airtable_record_id",
            "created_at", "update_at", "live", "archived"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "attribute": {
        "table_name": "brain_attribute",
        "airtable_table": "Attribute",
        "columns": ["id", "name_fr", "name_en", "category", "description_fr", "description_en",
                   "airtable_record_id",
                   "created_at", "update_at", "live", "archived", "important"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "attribute_mistake": {
        "table_name": "brain_attribute_mistake",
        "airtable_table": "Attribute-Mistake",
        "columns": ["id", "mistake_id", "vocab_matched_id",
                    "attribute_expected_id", "attribute_matched_id",
                    "hint_ids",
                    "airtable_record_id",
                    "created_at", "update_at", "live", "archived"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "hint": {
        "table_name": "brain_hint",
        "airtable_table": "Hint",
        "columns": ["id", "name", "button", "hint_level", "usage", "type",
                   "media_kind", "text_en", "text_fr", "text_phonetic",
                   "media_url", "applies_to_tier",
                   "bonus_malus_ids", "mistake_ids", "feedback_ids",
                   "airtable_record_id", 
                   "created_at", "update_at", "live", "archived"],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    },
    "interaction_type": {
        "table_name": "brain_interaction_type",
        "airtable_table": "Type",
        "columns": ["id", "name", "boredom", "description", "session_mood_ids",
                   "answer_mode",
                   "airtable_record_id", 
                   "created_at", "update_at", "live"]
    },
    "combination": {
        "table_name": "brain_combination",
        "airtable_table": "Combination",
        "columns": ["id", "name", "boredom", "subtopic", "transcription", "intent",
                   "airtable_record_id", 
                   "created_at", "update_at", "live"]
    },
    "session_mood": {
        "table_name": "brain_session_mood",
        "airtable_table": "SessionMood",
        "columns": ["id", "name", "description",
                   "airtable_record_id", 
                   "created_at", "update_at", "live"]
    },
    "interest": {
        "table_name": "brain_interest",
        "airtable_table": "Interest",
        "columns": ["id", "name", "subtopic_ids",
                   "airtable_record_id", 
                   "created_at", "update_at", "live"]
    },
    "user_goal": {
        "table_name": "brain_user_goal",
        "airtable_table": "User Goal",
        "columns": ["id", "name", "airtable_record_id",
                   "created_at", "update_at", "live"]
    },
    "bonus_malus": {
        "table_name": "brain_bonus_malus",
        "airtable_table": "Bonus-Malus",
        "columns": [
            "id", "name_fr", "name_en", "description", 
            "level_from", "level_to",
            "bonus_malus_type",
            "rule_code",
            "value",
            "priority",
            "conditions",
            "scope",
            "airtable_record_id", 
            "created_at", "update_at", "live", "archived"
        ],
        "timestamp_field": "LastContentSyncedAt",
        "use_now_timestamp": True
    }
}

# Utility functions
def convert_timestamps(entry_data: Dict) -> Dict:
    """Convert timestamp fields from milliseconds to datetime.

    lastModifiedTimeRef is deprecated (per-lifecycle sync timestamps replace it).
    When present, it still drives update_at; when absent, update_at falls back to
    the current server time. It is no longer written to last_modified_time_ref.
    """
    result = entry_data.copy()
    if 'createdAt' in result:
        result['created_at'] = datetime.utcfromtimestamp(result.pop('createdAt') / 1000)
    last_modified = result.pop('lastModifiedTimeRef', None)
    if last_modified is not None:
        result['update_at'] = datetime.utcfromtimestamp(last_modified / 1000)
    else:
        result['update_at'] = datetime.utcnow()
    return result

def prepare_entry_data(entry: BaseEntry, entity_type: str) -> Dict:
    """Convert Pydantic model to database-ready dict"""
    data = entry.dict()
    
    # Convert field names for database
    field_mappings = {
        "transcriptionFr": "transcription_fr",
        "transcriptionEn": "transcription_en", 
        "transcriptionAdjusted": "transcription_adjusted",
        "transcriptionPhonetic": "transcription_phonetic",
        "answerOptimumLevel": "answer_optimum_level",
        "entityTypeId": "entity_type_id",
        "entityPriority": "entity_priority",
        "expectedNotionIds": "expected_notion_id",
        "interactionNotion": "interaction_notion",
        "expectedIntentIds": "expected_intent_id",
        "groupVocabIds": "group_vocab_ids",
        "matchedReferralVocabIds": "matched_referral_vocab_ids",
        "expectedEntitiesIds": "expected_entities_id",
        "expectedVocabIds": "expected_vocab_id",
        "goalId": "goal_id",
        "interactionVocabIds": "interaction_vocab_id",
        "airtableRecordId": "airtable_record_id",
        "hintIds": "hint_ids",
        "interactionTypeId": "interaction_type_id",
        "interactionOptimumLevel": "interaction_optimum_level",
        "nameFr": "name_fr",
        "nameEn": "name_en",
        "descriptionFr": "description_fr",
        "descriptionEn": "description_en",
        "levelFrom": "level_from",
        "levelOwned": "level_owned",
        "masteryRatio": "mastery_ratio",
        "levelTo": "level_to",
        "sessionMood": "session_mood",
        "sessionMoodIds": "session_mood_ids",
        "subtopicsIds": "subtopic_ids",
        "subtopicId": "subtopic_id",
        "topicEn": "topic_en",
        "topicFr": "topic_fr",
        "levelAnswerRate": "level_answer_rate",
        "allMatchedSameInteractionIds": "all_matched_same_interaction_ids",
        "allMatchedFollowInteractionIds": "all_matched_follow_interaction_ids",
        "allMatchedBonusMalusIds": "all_matched_bonus_malus_ids",
        "feedbackIds": "feedback_ids",
        "hintLevel": "hint_level",
        "mediaKind": "media_kind",
        "textEn": "text_en",
        "textFr": "text_fr",
        "textPhonetic": "text_phonetic",
        "mediaUrl": "media_url",
        "appliesToTier": "applies_to_tier",
        "bonusMalusIds": "bonus_malus_ids",
        "bonusMalusType": "bonus_malus_type",
        "ruleCode": "rule_code",
        "userLevel": "user_level",
        "value": "value",
        "priority": "priority",
        "conditions": "conditions",
        "videoUrl": "video_url",
        "videoPosterUrl": "video_poster_url",
        "videoCoverUrl": "video_cover_url",
        "iconUrl": "icon_url",
        "userGoalIds": "user_goal_ids",
        "matchedAsVariantIds": "matched_as_variant_ids",
        "imageUrl": "image_url",
        "answerMode": "answer_mode",
        "interactionId": "interaction_id",
        "answerId": "answer_id",
        "timerSeconds": "timer_seconds",
        "selectionMode": "selection_mode",
        "entryPoint": "entry_point",
        "entryPointType": "entry_point_type",
        "isButton": "is_button",
        "audioNormalUrl": "audio_normal_url",
        "audioSlowUrl": "audio_slow_url",
        "mistakeIds": "mistake_ids",
        "requiredNotionIds": "required_notion_ids",
        "trickyVocabIds": "tricky_vocab_ids",
        "matchedNotionIds": "matched_notion_ids",
        "notionId": "notion_id",
        "notionRank": "notion_rank",
        "vocabIds": "vocab_ids",
        "mistakeId": "mistake_id",
        "vocabMatchedId": "vocab_matched_id",
        "attributeExpectedId": "attribute_expected_id",
        "attributeMatchedId": "attribute_matched_id",
        "attributeIds": "attribute_ids",
        "pairingAttributeIds": "pairing_attribute_ids",
        "levelOwn": "level_own",
        "interactionAttributeIds": "interaction_attribute_ids",
        "expectedAttributeIds": "expected_attribute_ids",
        "variantIds": "variant_ids",
        "followUpIds": "follow_up_ids",
        "notionStepIds": "notion_step_ids",
        "answerType": "answer_type",
        "answerTypicality": "answer_typicality",
        "neverAButton": "never_a_button"
    }
    
    for old_key, new_key in field_mappings.items():
        if old_key in data:
            data[new_key] = data.pop(old_key)
    
    return convert_timestamps(data)

# Enhanced Airtable update with retry logic
async def update_airtable_status(record_id: str, fields: dict, table_name: str, max_retries: int = 2):
    """Update Airtable with retry logic"""
    url = f"{AIRTABLE_BASE_URL}/{table_name}/{record_id}"
    payload = {"fields": fields}
    
    for attempt in range(max_retries + 1):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.patch(url, json=payload, headers=HEADERS)
                response.raise_for_status()
                logger.info(f"Airtable updated: {table_name}/{record_id}")
                return
                
        except httpx.TimeoutException:
            if attempt < max_retries:
                logger.warning(f"Airtable timeout, retrying {attempt + 1}/{max_retries}")
                await asyncio.sleep(1)
                continue
            logger.error(f"Airtable update failed after {max_retries} retries")
            raise HTTPException(status_code=408, detail="Airtable update timeout")
            
        except httpx.HTTPStatusError as e:
            logger.error(f"Airtable API error: {e.response.status_code}")
            raise HTTPException(status_code=e.response.status_code, detail=e.response.text)

# Generic sync function
async def sync_entity_to_database(entry_data: Dict, config: Dict) -> None:
    """Generic function to sync any entity to database with array handling"""
    async with db_pool.get_connection() as conn:
        async with conn.transaction():
            
            # Build dynamic query
            #
            # Identifiers are double-quoted at every site. No current column
            # collides with a PostgreSQL reserved word, but a future one named
            # `order`, `user`, `default`, `group`, `limit`, `check`, `table`,
            # `references`, `primary`, `unique` or `constraint` would otherwise
            # break its table's sync with a syntax error pointing at the
            # generated query rather than at the offending column name.
            #
            # Safe because every brain_* identifier is lowercase [a-z0-9_]:
            # quoted identifiers are case-sensitive in Postgres, so "Name"
            # would NOT match a column created as name. Verified across all
            # 341 columns of all 20 tables. If a mixed-case column is ever
            # added, this must be revisited.
            columns = config["columns"]
            table_name = config["table_name"]
            placeholders = ', '.join([f'${i+1}' for i in range(len(columns))])
            column_list = ', '.join([f'"{col}"' for col in columns])
            update_columns = [col for col in columns if col != 'id']
            update_set = ', '.join([f'"{col}" = EXCLUDED."{col}"' for col in update_columns])

            query = f"""
                INSERT INTO "{table_name}" ({column_list})
                VALUES ({placeholders})
                ON CONFLICT ("id") DO UPDATE SET {update_set};
            """
            
            # Handle special cases (arrays, etc.)
            values = []
            for col in columns:
                value = entry_data.get(col)
                # CHANGE 1: Add 'expected_intent_id' to this list (just add it to the existing list)
                if col in ['intents', 'expected_entities_id', 'expected_vocab_id', 'expected_notion_id', 'interaction_notion', 'expected_intent_id', 'interaction_vocab_id', 'session_mood_ids', 'subtopic_ids', 'hint_ids', 'user_goal_ids', 'matched_as_variant_ids', 'mistake_ids', 'vocab_ids', 'group_vocab_ids', 'matched_referral_vocab_ids', 'gender', 'plural', 'all_matched_same_interaction_ids', 'all_matched_follow_interaction_ids', 'all_matched_bonus_malus_ids', 'feedback_ids', 'attribute_ids', 'interaction_attribute_ids', 'expected_attribute_ids', 'variant_ids', 'follow_up_ids', 'pairing_attribute_ids', 'required_notion_ids', 'tricky_vocab_ids', 'matched_notion_ids', 'bonus_malus_ids', 'notion_step_ids'] and isinstance(value, list):
                    values.append(value)  # PostgreSQL will handle the array
                else:
                    values.append(value)
            
            await conn.execute(query, *values)
            
            # Enhanced logging for vocab syncing
            if config["table_name"] == "brain_vocab":
                # CHANGE 2: Add expected_intent_id to the logging (just add it to the existing log)
                logger.info(f"Vocab synced: id={entry_data.get('id')}, "
                           f"entity_type_id={entry_data.get('entity_type_id')}, "
                           f"expected_notion_id={entry_data.get('expected_notion_id')}, "
                           f"expected_intent_id={entry_data.get('expected_intent_id')}")
            elif config["table_name"] == "brain_interaction":
                logger.info(f"Interaction synced: id={entry_data.get('id')}, "
                           f"expected_entities_id={entry_data.get('expected_entities_id')}, "
                           f"expected_vocab_id={entry_data.get('expected_vocab_id')}, "
                           f"expected_notion_id={entry_data.get('expected_notion_id')}, "
                           f"interaction_notion={entry_data.get('interaction_notion')}, "
                           f"interaction_vocab_id={entry_data.get('interaction_vocab_id')}")

# Background task for Airtable updates
async def background_airtable_update(record_id: str, timestamp: int, table_name: str,
                                     timestamp_field: str = "LastModifiedSaved"):
    """Background task to update Airtable without blocking the response"""
    try:
        await update_airtable_status(
            record_id=record_id,
            fields={timestamp_field: timestamp},
            table_name=table_name
        )
    except Exception as e:
        logger.error(f"Background Airtable update failed: {e}")

# Generic webhook endpoint
async def generic_sync_webhook(entry: BaseEntry, entity_type: str, background_tasks: BackgroundTasks):
    """Generic webhook handler for all entity types"""
    start_time = time.time()
    
    try:
        logger.info(f"Starting {entity_type} sync for {entry.id}")
        
        config = SYNC_CONFIGS[entity_type]
        entry_data = prepare_entry_data(entry, entity_type)
        
        # Sync to database
        await sync_entity_to_database(entry_data, config)
        
        # Queue background Airtable update
        timestamp_field = config.get("timestamp_field", "LastModifiedSaved")
        if config.get("use_now_timestamp", False):
            sync_timestamp = int(time.time() * 1000)
        else:
            sync_timestamp = entry.lastModifiedTimeRef or int(time.time() * 1000)

        background_tasks.add_task(
            background_airtable_update,
            entry.airtableRecordId,
            sync_timestamp,
            config["airtable_table"],
            timestamp_field
        )
        
        elapsed = time.time() - start_time
        logger.info(f"{entity_type.title()} sync completed in {elapsed:.2f}s")
        
        return {
            "message": f"{entity_type.title()} synced successfully",
            "entry_id": entry.id,
            "airtable_record_id": entry.airtableRecordId,
            "execution_time": f"{elapsed:.2f}s"
        }
        
    except Exception as e:
        elapsed = time.time() - start_time
        logger.error(f"{entity_type.title()} sync failed after {elapsed:.2f}s: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# Specific webhook endpoints using the generic function
@router.post("/webhook-sync-answer")
async def webhook_sync_answer(entry: AnswerEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "answer", background_tasks)

@router.post("/webhook-sync-interaction")
async def webhook_sync_interaction(entry: InteractionEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "interaction", background_tasks)

@router.post("/webhook-sync-vocab")
async def webhook_sync_vocab(entry: VocabEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "vocab", background_tasks)

@router.post("/webhook-sync-intent")
async def webhook_sync_intent(entry: IntentEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "intent", background_tasks)

@router.post("/webhook-sync-subtopic")
async def webhook_sync_subtopic(entry: SubtopicEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "subtopic", background_tasks)

@router.post("/webhook-sync-interaction-answer")
async def webhook_sync_interaction_answer(entry: InteractionAnswerEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "interaction_answer", background_tasks)

@router.post("/webhook-sync-initial-interaction")
async def webhook_sync_initial_interaction(entry: InitialInteractionEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "initial_interaction", background_tasks)

@router.post("/webhook-sync-entity")
async def webhook_sync_entity(entry: EntityEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "entity", background_tasks)

@router.post("/webhook-sync-notion")
async def webhook_sync_notion(entry: NotionEntry, background_tasks: BackgroundTasks):
    """Webhook endpoint to sync notion data from Airtable"""
    return await generic_sync_webhook(entry, "notion", background_tasks)

@router.post("/webhook-sync-notion-step")
async def webhook_sync_notion_step(entry: NotionStepEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "notion_step", background_tasks)

@router.post("/webhook-sync-bonus-malus")
async def webhook_sync_bonus_malus(entry: BonusMalusEntry, background_tasks: BackgroundTasks):
    """Webhook endpoint to sync bonus-malus data from Airtable"""
    return await generic_sync_webhook(entry, "bonus_malus", background_tasks)

@router.post("/webhook-sync-hint")
async def webhook_sync_hint(entry: HintEntry, background_tasks: BackgroundTasks):
    """Webhook endpoint to sync hint data from Airtable"""
    return await generic_sync_webhook(entry, "hint", background_tasks)

@router.post("/webhook-sync-type")
async def webhook_sync_interaction_type(entry: InteractionTypeEntry, background_tasks: BackgroundTasks):
    """Webhook endpoint to sync interaction type data from Airtable"""
    return await generic_sync_webhook(entry, "interaction_type", background_tasks)

@router.post("/webhook-sync-combination")
async def webhook_sync_combination(entry: CombinationEntry, background_tasks: BackgroundTasks):
    """Webhook endpoint to sync combination data from Airtable"""
    return await generic_sync_webhook(entry, "combination", background_tasks)

@router.post("/webhook-sync-session-mood")
async def webhook_sync_session_mood(entry: SessionMoodEntry, background_tasks: BackgroundTasks):
    """Webhook endpoint to sync session mood data from Airtable"""
    return await generic_sync_webhook(entry, "session_mood", background_tasks)

@router.post("/webhook-sync-interest")
async def webhook_sync_interest(entry: InterestEntry, background_tasks: BackgroundTasks):
    """Webhook endpoint to sync interest data from Airtable"""
    return await generic_sync_webhook(entry, "interest", background_tasks)

@router.post("/webhook-sync-mistake")
async def webhook_sync_mistake(entry: MistakeEntry, background_tasks: BackgroundTasks):
    """Webhook endpoint to sync mistake data from Airtable"""
    return await generic_sync_webhook(entry, "mistake", background_tasks)

@router.post("/webhook-sync-attribute")
async def sync_attribute_webhook(entry: AttributeEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "attribute", background_tasks)

@router.post("/webhook-sync-attribute-mistake")
async def sync_attribute_mistake_webhook(entry: AttributeMistakeEntry, background_tasks: BackgroundTasks):
    return await generic_sync_webhook(entry, "attribute_mistake", background_tasks)

@router.post("/webhook-sync-user-goal")
async def webhook_sync_user_goal(entry: UserGoalEntry, background_tasks: BackgroundTasks):
    """Webhook endpoint to sync user goal data from Airtable"""
    return await generic_sync_webhook(entry, "user_goal", background_tasks)

# Health check endpoint
@router.get("/sync-health")
async def sync_health():
    """Health check for sync services"""
    try:
        # Test database connection
        async with db_pool.get_connection() as conn:
            await conn.fetchval("SELECT 1")
        
        # Test Airtable connection
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{AIRTABLE_BASE_URL}/Answer", headers=HEADERS, params={"maxRecords": 1})
            response.raise_for_status()
        
        return {"status": "healthy", "database": "ok", "airtable": "ok"}
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        return {"status": "unhealthy", "error": str(e)}
        
