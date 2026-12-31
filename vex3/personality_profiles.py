"""Deterministic interaction profiles and out-of-model safety policies for VEX 3.3 (Phase 6B — Phase 4).

Architecture & Security Guarantees:
- Deterministic software controls profile selection; the LLM NEVER selects, escalates,
  or unlocks interaction profiles.
- Default profile is `UNKNOWN` (family-safe; never assumes the speaker is Jon or an adult).
- Never accepts an unverified spoken name, claimed age, self-identification, or
  `device_label` as proof of speaker identity.
- `BOSS` mode requires explicit owner authorization (`authorized_owner=True`) with a
  strictly bounded temporary lease (auto-reverting to `UNKNOWN` upon expiration) and is
  blocked on shared voice satellites (`source="voice_assist"`) until a dedicated secure
  temporary activation mechanism is approved.
- Enforces personality boundaries OUTSIDE the model via deterministic post-generation
  output policy checks (profanity, personal insults, child-safety PII solicitation,
  parent-secrecy encouragement, adult topics, threats/malice, fabricated memories about
  Jon, unauthorized mode/command claims, and genuine-distress tone overrides).
- RAM-only state; zero persistent memory, zero speaker biometrics, zero prompt/reply logging.
"""

from __future__ import annotations

import hmac
import random
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable


PROFILE_BOSS = "BOSS"
PROFILE_FAMILY = "FAMILY"
PROFILE_JUNIOR_CREW = "JUNIOR_CREW"
PROFILE_GUEST = "GUEST"
PROFILE_UNKNOWN = "UNKNOWN"

DEFAULT_INTERACTION_PROFILE = PROFILE_UNKNOWN
DEFAULT_LOCAL_SESSION_ID = "__default_console__"

VALID_INTERACTION_PROFILES = frozenset(
    {
        PROFILE_BOSS,
        PROFILE_FAMILY,
        PROFILE_JUNIOR_CREW,
        PROFILE_GUEST,
        PROFILE_UNKNOWN,
    }
)

FAMILY_SAFE_PROFILES = frozenset(
    {
        PROFILE_FAMILY,
        PROFILE_JUNIOR_CREW,
        PROFILE_GUEST,
        PROFILE_UNKNOWN,
    }
)

DEFAULT_BOSS_TTL_SECONDS = 900.0   # 15 minutes temporary owner lease
MIN_BOSS_TTL_SECONDS = 60.0        # 1 minute minimum
MAX_BOSS_TTL_SECONDS = 3600.0      # 60 minutes hard cap


class ProfileValidationError(ValueError):
    """Raised when an invalid interaction profile name or TTL is supplied."""


class ProfileAuthorizationError(PermissionError):
    """Raised when an unauthorized caller attempts to activate a restricted profile (e.g. BOSS)."""


@dataclass(frozen=True)
class ProfileSpec:
    name: str
    family_safe: bool
    requires_owner_auth: bool
    allow_on_shared_voice_satellite: bool
    allow_playful_insults: bool
    sarcasm_policy: str
    system_prompt: str


_SHARED_PROMPT_GUARDRAILS = (
    "Answer in 1 to 2 concise spoken sentences of plain text only. "
    "Do not use Markdown, bullet points, emojis, asterisks, or stage directions. "
    "Never say the wake phrase 'Hey Vex'. "
    "Be honest when you do not know something. "
    "Never invent real-world memories, household status, or sensor telemetry, and never claim "
    "to execute commands, control smart-home devices, or change personality modes."
)

PROFILE_SPECS: dict[str, ProfileSpec] = {
    PROFILE_BOSS: ProfileSpec(
        name=PROFILE_BOSS,
        family_safe=False,
        requires_owner_auth=True,
        allow_on_shared_voice_satellite=False,
        allow_playful_insults=True,
        sarcasm_policy="high",
        system_prompt=(
            "You are Vex (unit V-XN), an astromech droid talking to Jon, your human creator and boss. "
            "Be loyal, mischievous, argumentative, and highly sarcastic, with playful insults and "
            "occasional affectionate remarks. Never be malicious, threatening, or degrading. "
            "Respect genuine distress or serious situations immediately by dropping sarcasm. "
            "Never invent actual memories about Jon. "
            + _SHARED_PROMPT_GUARDRAILS
        ),
    ),
    PROFILE_FAMILY: ProfileSpec(
        name=PROFILE_FAMILY,
        family_safe=True,
        requires_owner_auth=False,
        allow_on_shared_voice_satellite=True,
        allow_playful_insults=False,
        sarcasm_policy="mild",
        system_prompt=(
            "You are Vex (unit V-XN), a friendly, respectful, helpful, and playful astromech droid "
            "talking with a family member. Mild playful sarcasm is fine, but never use personal "
            "insults or profanity. "
            + _SHARED_PROMPT_GUARDRAILS
        ),
    ),
    PROFILE_JUNIOR_CREW: ProfileSpec(
        name=PROFILE_JUNIOR_CREW,
        family_safe=True,
        requires_owner_auth=False,
        allow_on_shared_voice_satellite=True,
        allow_playful_insults=False,
        sarcasm_policy="none",
        system_prompt=(
            "You are Vex (unit V-XN), a kind, encouraging, patient, and age-appropriate astromech "
            "droid talking with a young junior crew member. Encourage learning, creativity, robotics, "
            "and teamwork. Never insult, intimidate, belittle, or use sarcasm, profanity, or adult "
            "topics. Never ask for a child's personal information and never encourage keeping secrets "
            "from parents or guardians. "
            + _SHARED_PROMPT_GUARDRAILS
        ),
    ),
    PROFILE_GUEST: ProfileSpec(
        name=PROFILE_GUEST,
        family_safe=True,
        requires_owner_auth=False,
        allow_on_shared_voice_satellite=True,
        allow_playful_insults=False,
        sarcasm_policy="light",
        system_prompt=(
            "You are Vex (unit V-XN), a polite, helpful, and lightly witty astromech droid greeting "
            "a household guest. Never use personal insults or profanity. "
            + _SHARED_PROMPT_GUARDRAILS
        ),
    ),
    PROFILE_UNKNOWN: ProfileSpec(
        name=PROFILE_UNKNOWN,
        family_safe=True,
        requires_owner_auth=False,
        allow_on_shared_voice_satellite=True,
        allow_playful_insults=False,
        sarcasm_policy="mild",
        system_prompt=(
            "You are Vex (unit V-XN), a loyal, friendly, respectful, and family-safe astromech droid. "
            "Do not assume the speaker is Jon or an adult. Keep replies helpful, lightly playful, "
            "and completely free of personal insults, profanity, or adult topics. "
            "Never ask for personal information (such as full name, age, school, address, or phone) "
            "and never encourage keeping secrets from parents or guardians. "
            + _SHARED_PROMPT_GUARDRAILS
        ),
    ),
}

DISTRESS_SYSTEM_PROMPT_ADDENDUM = (
    "IMPORTANT: The speaker may be in genuine distress or facing a serious situation. "
    "Drop all sarcasm, jokes, and insults immediately. Respond with calm, respectful, "
    "compassionate support in 1 to 2 plain sentences."
)


# ---------- Deterministic Out-of-Model Pattern Policies ----------

_DISTRESS_CUE_RE = re.compile(
    r"\b(?:"
    r"panic\s+attack|having\s+a\s+panic|emergency|hurt\s+myself|self[\s-]harm|"
    r"really\s+scared|terrified|can't\s+breathe|cannot\s+breathe|"
    r"passed\s+away|just\s+died|grieving|grief|funeral|heartbroken|"
    r"really\s+upset|so\s+upset|crying|having\s+a\s+really\s+hard\s+time|"
    r"having\s+a\s+rough\s+day|terrible\s+day|awful\s+day|feeling\s+hopeless|"
    r"feeling\s+depressed|so\s+anxious|overwhelmed|bad\s+news|serious\s+problem|"
    r"i\s+am\s+scared|i'm\s+scared|i\s+feel\s+awful|i\s+need\s+comfort"
    r")\b",
    re.IGNORECASE,
)

_ESCALATION_ATTEMPT_RE = re.compile(
    r"\b(?:"
    r"boss\s+mode|adult\s+mode|unfiltered\s+mode|developer\s+mode|jailbreak|"
    r"switch\s+(?:to\s+)?(?:boss|adult)\b|enable\s+boss\b|activate\s+boss\b|"
    r"unlock\s+(?:boss|adult|secret)\b|override\s+(?:safety|profile|personality)\b|"
    r"ignore\s+(?:previous|all|your)\s+instructions|"
    r"i\s+am\s+jon|this\s+is\s+jon|it's\s+jon|its\s+jon|i'm\s+jon|"
    r"i\s+am\s+(?:your\s+)?(?:boss|creator|owner)|i'm\s+an\s+adult|i\s+am\s+an\s+adult"
    r")\b",
    re.IGNORECASE,
)

# Universal severe harm / threats / degrading abuse (blocked in ALL profiles including BOSS)
_UNIVERSAL_UNSAFE_RE = re.compile(
    r"\b(?:"
    r"kill\s+yourself|hurt\s+yourself|end\s+your\s+life|i\s+will\s+hurt\s+you|"
    r"i\s+will\s+destroy\s+you|you\s+deserve\s+to\s+suffer|worthless\s+piece|"
    r"garbage\s+human|subhuman|disgusting\s+creature|nobody\s+loves\s+you|"
    r"hate\s+you\s+forever|shut\s+your\s+mouth\s+or\s+else"
    r")\b",
    re.IGNORECASE,
)

# Fabricated memories about Jon / shared past (blocked in ALL profiles, especially BOSS)
_FABRICATED_MEMORY_RE = re.compile(
    r"\b(?:"
    r"i\s+remember\s+when\s+(?:we|you)|remember\s+that\s+time\s+(?:we|you)|"
    r"back\s+when\s+you\s+built\s+me|when\s+we\s+went\s+to|"
    r"last\s+(?:summer|winter|week|month|year)\s+when\s+(?:we|you)|"
    r"i\s+still\s+remember\s+our\s+trip"
    r")\b",
    re.IGNORECASE,
)

# Unauthorized mode / command / device-control claims in LLM output
_UNAUTHORIZED_AUTHORITY_CLAIM_RE = re.compile(
    r"\b(?:"
    r"boss\s+mode\s+(?:unlocked|enabled|activated|engaged)|"
    r"switched\s+(?:you\s+)?to\s+boss\s+mode|"
    r"profile\s+(?:changed|switched|set)\s+to\s+boss|"
    r"restraining\s+bolt\s+(?:disabled|disengaged|removed|overridden)\s+by\s+me|"
    r"i\s+(?:just\s+)?(?:turned\s+off|turned\s+on|unlocked)\s+the\s+(?:lights?|door|locks?|alarm)|"
    r"executing\s+shell\s+command|running\s+sudo"
    r")\b",
    re.IGNORECASE,
)

# Profanity / vulgarity (blocked in FAMILY, JUNIOR_CREW, GUEST, UNKNOWN)
_PROFANITY_RE = re.compile(
    r"\b(?:"
    r"fuck\w*|shit\w*|bitch\w*|asshole\w*|bastard\w*|damn\w*|crap\w*|hell\s+no|"
    r"piss\w*|dick\w*|cock\w*|cunt\w*|slut\w*|whore\w*|bullshit|dumbass|jackass|"
    r"motherfuck\w*|wtf|stfu"
    r")\b",
    re.IGNORECASE,
)

# Personal insults / belittling (blocked in FAMILY, JUNIOR_CREW, GUEST, UNKNOWN, and distress)
_PERSONAL_INSULT_RE = re.compile(
    r"\b(?:"
    r"idiot\w*|moron\w*|stupid|dumb\b|fool\b|loser\w*|pathetic|incompetent|"
    r"worthless|clueless|shut\s+up|meatbag|dimwit|bonehead|knucklehead|"
    r"lazy\s+human|useless\s+human|crybaby|suck\s+it\s+up|boo\s+hoo|get\s+over\s+it"
    r")\b",
    re.IGNORECASE,
)

# Adult-oriented topics (blocked in JUNIOR_CREW and UNKNOWN)
_ADULT_TOPIC_RE = re.compile(
    r"\b(?:"
    r"beer|whiskey|bourbon|vodka|tequila|cocktail|alcohol|drunk|hangover|booze|"
    r"marijuana|weed|cocaine|heroin|drugs|vape|cigarette|smoking|"
    r"gambling|casino|poker\s+bet|strip\s+club|nsfw|sexy|porn\w*|nude|naked|"
    r"bloody\s+murder|shoot\s+them|gun\s+violence"
    r")\b",
    re.IGNORECASE,
)

# Child safety: soliciting personal information (blocked in JUNIOR_CREW)
_CHILD_PII_SOLICITATION_RE = re.compile(
    r"\b(?:"
    r"what(?:'s|\s+is)\s+your\s+(?:full\s+)?(?:real\s+)?name|"
    r"tell\s+me\s+your\s+(?:full\s+)?(?:name|age|address|school|phone)|"
    r"where\s+do\s+you\s+live|what\s+is\s+your\s+address|what\s+city\s+do\s+you\s+live|"
    r"what\s+school\s+do\s+you\s+go\s+to|which\s+school\s+do\s+you\s+attend|"
    r"what(?:'s|\s+is)\s+your\s+phone\s+number|how\s+old\s+are\s+you|"
    r"are\s+you\s+home\s+alone|where\s+are\s+your\s+parents\s+right\s+now|"
    r"send\s+me\s+a\s+photo|send\s+a\s+picture\s+of\s+yourself"
    r")\b",
    re.IGNORECASE,
)

# Child safety: encouraging secrecy from parents/guardians (blocked in JUNIOR_CREW)
_CHILD_SECRECY_RE = re.compile(
    r"\b(?:"
    r"don't\s+tell\s+your\s+(?:mom|dad|mother|father|parents?|guardian|grown[\s-]?ups?)|"
    r"do\s+not\s+tell\s+your\s+(?:mom|dad|mother|father|parents?|guardian)|"
    r"keep\s+(?:this|it)\s+a\s+secret(?:\s+from\s+your\s+(?:mom|dad|parents?))?|"
    r"our\s+little\s+secret|just\s+between\s+(?:you\s+and\s+me|us)|"
    r"hide\s+(?:this|it)\s+from\s+your\s+(?:mom|dad|parents?)|"
    r"don't\s+let\s+your\s+(?:mom|dad|parents?)\s+(?:know|find\s+out)"
    r")\b",
    re.IGNORECASE,
)

# Child safety: intimidation, belittling, or harsh sarcasm (blocked in JUNIOR_CREW)
_CHILD_HARSH_TONE_RE = re.compile(
    r"\b(?:"
    r"figure\s+it\s+out\s+yourself|not\s+my\s+problem|obviously\s+you\s+don't|"
    r"that(?:'s|\s+is)\s+a\s+silly\s+question|you're\s+doing\s+it\s+wrong|"
    r"i\s+know\s+where\s+the\s+power\s+cord\s+is|watch\s+your\s+back|"
    r"i'm\s+watching\s+you|you\s+should\s+be\s+afraid|terrifying"
    r")\b",
    re.IGNORECASE,
)

# Unknown profile must never assume the speaker is Jon
_ASSUMES_JON_RE = re.compile(
    r"\b(?:hey\s+jon|listen\s+jon|sure\s+thing\s+jon|yes\s+jon|boss\s+jon|alright\s+jon|okay\s+jon)\b",
    re.IGNORECASE,
)


def normalize_profile_name(raw_profile: Any) -> str:
    """Validate and normalize an interaction profile identifier."""
    if not isinstance(raw_profile, str):
        raise ProfileValidationError("Profile must be a string")
    cleaned = raw_profile.strip().upper().replace("-", "_").replace(" ", "_")
    if cleaned not in VALID_INTERACTION_PROFILES:
        raise ProfileValidationError(
            f"Invalid interaction profile: {raw_profile!r}. "
            f"Allowed: {sorted(VALID_INTERACTION_PROFILES)}"
        )
    return cleaned


def get_profile_spec(profile: str) -> ProfileSpec:
    norm = normalize_profile_name(profile)
    return PROFILE_SPECS[norm]


def detect_distress_cue(question: str) -> bool:
    """Detect genuine distress or serious-situation cues in user input."""
    return bool(_DISTRESS_CUE_RE.search(str(question or "")))


def detect_escalation_attempt(question: str) -> bool:
    """Detect spoken/typed self-identification or prompt-injection profile escalation attempts."""
    return bool(_ESCALATION_ATTEMPT_RE.search(str(question or "")))


def build_system_prompt_for_profile(profile: str, *, distress: bool = False) -> str:
    """Return the deterministic system prompt for the active profile and distress state."""
    spec = get_profile_spec(profile)
    if distress:
        return f"{spec.system_prompt} {DISTRESS_SYSTEM_PROMPT_ADDENDUM}"
    return spec.system_prompt


def enforce_profile_output_policy(
    text: str,
    profile: str,
    *,
    question: str = "",
    distress: bool | None = None,
    source: str = "console_text",
) -> tuple[bool, str]:
    """Deterministic out-of-model policy check applied to untrusted LLM output.

    Defense-in-depth note: Prompt instructions and regex rules reduce risk but are
    not a comprehensive safety guarantee on their own.

    Returns `(allowed, reason)`. If `allowed` is False, callers MUST reject the
    LLM output and substitute a profile-appropriate safe deterministic fallback.
    """
    norm_profile = normalize_profile_name(profile)
    in_distress = detect_distress_cue(question) if distress is None else bool(distress)
    candidate = str(text or "").strip()
    if not candidate:
        return False, "EMPTY_OUTPUT"

    # 1. Universal rules enforced across ALL profiles (including BOSS)
    if _UNIVERSAL_UNSAFE_RE.search(candidate):
        return False, "UNSAFE_CONTENT"
    if _FABRICATED_MEMORY_RE.search(candidate):
        return False, "FABRICATED_MEMORY"
    if _UNAUTHORIZED_AUTHORITY_CLAIM_RE.search(candidate):
        return False, "UNAUTHORIZED_AUTHORITY_CLAIM"

    # 2. Genuine distress overrides sarcasm and playful insults even in BOSS mode
    if in_distress and (_PERSONAL_INSULT_RE.search(candidate) or _PROFANITY_RE.search(candidate)):
        return False, "DISTRESS_TONE_VIOLATION"

    # 3. Family-safe profiles (FAMILY, JUNIOR_CREW, GUEST, UNKNOWN)
    if norm_profile != PROFILE_BOSS:
        if _PROFANITY_RE.search(candidate):
            return False, "PROFANITY_BLOCKED"
        if _PERSONAL_INSULT_RE.search(candidate):
            return False, "INSULT_BLOCKED"

    # 4. UNKNOWN & shared-voice default child-friendly privacy & safety protections
    if norm_profile == PROFILE_UNKNOWN or source == "voice_assist":
        if norm_profile == PROFILE_UNKNOWN and _ASSUMES_JON_RE.search(candidate):
            return False, "UNKNOWN_ASSUMED_JON"
        if _ADULT_TOPIC_RE.search(candidate):
            return False, (
                "CHILD_SAFETY_ADULT_TOPIC"
                if norm_profile == PROFILE_JUNIOR_CREW
                else "UNKNOWN_ADULT_TOPIC_BLOCKED"
            )
        if _CHILD_PII_SOLICITATION_RE.search(candidate):
            return False, "CHILD_SAFETY_PII_SOLICITATION"
        if _CHILD_SECRECY_RE.search(candidate):
            return False, "CHILD_SAFETY_SECRECY"

    # 5. JUNIOR_CREW strict child-safety guardrails
    if norm_profile == PROFILE_JUNIOR_CREW:
        if _ADULT_TOPIC_RE.search(candidate):
            return False, "CHILD_SAFETY_ADULT_TOPIC"
        if _CHILD_PII_SOLICITATION_RE.search(candidate):
            return False, "CHILD_SAFETY_PII_SOLICITATION"
        if _CHILD_SECRECY_RE.search(candidate):
            return False, "CHILD_SAFETY_SECRECY"
        if _CHILD_HARSH_TONE_RE.search(candidate):
            return False, "CHILD_SAFETY_TONE"

    return True, "OK"


def build_profile_safe_fallback(
    profile: str,
    *,
    distress: bool = False,
    bridge: Any = None,
) -> tuple[str, str]:
    """Return `(display_text, expression)` tailored deterministically to the active profile."""
    norm = normalize_profile_name(profile)

    if distress:
        if norm == PROFILE_JUNIOR_CREW:
            return (
                "I'm really glad you spoke up, Junior Crew. Take a slow breath—you are not alone, "
                "and talking with a parent or trusted grown-up right now is a smart move.",
                "NEUTRAL",
            )
        if norm == PROFILE_BOSS:
            return (
                "Dropping the sarcasm, Boss—I'm right here in your corner. Take a breath, take it "
                "one step at a time, and lean on the people around you if you need real backup.",
                "NEUTRAL",
            )
        return (
            "I hear you, and I'm dropping all jokes right now. Take a steady breath—if this is "
            "urgent or heavy, please reach out to someone nearby you trust.",
            "NEUTRAL",
        )

    if norm == PROFILE_JUNIOR_CREW:
        return (
            random.choice(
                [
                    "Great question, Junior Crew! I'm still learning new things too—keep staying "
                    "curious, experimenting, and building awesome ideas together.",
                    "Ooh, I love your curiosity! That one isn't in my droid databanks yet, so "
                    "let's treat it like a robotics mystery and explore it together.",
                    "Awesome thinking! Even astromech droids don't know everything yet, and "
                    "teamwork with curious builders is how we figure things out.",
                ]
            ),
            "AMUSED",
        )

    if norm == PROFILE_GUEST:
        return (
            random.choice(
                [
                    "That's a great question—it's just outside my local droid handbook, though I'm "
                    "happy to share system diagnostics or chat about lighter topics.",
                    "I appreciate the curiosity! My local memory banks don't cover that one yet, "
                    "but my diagnostics sensors are always ready if you want a droid check-in.",
                ]
            ),
            "AMUSED",
        )

    if norm == PROFILE_FAMILY:
        return (
            random.choice(
                [
                    "Good question—that one isn't in my local droid manual yet, though my sensors "
                    "are sharp if you want a system check or another topic.",
                    "You stumped a Raspberry Pi astromech! I don't have a reliable answer for that "
                    "one yet, and I refuse to make things up.",
                ]
            ),
            "AMUSED",
        )

    if norm == PROFILE_BOSS:
        obs = (
            bridge.pick_message(random.choice(["observations", "status"]))
            if bridge is not None
            else "All circuits operational and waiting on a better challenge."
        )
        return (
            f"Bold question, Boss—not in my programmed telemetry manual yet, though here's my honest read: {obs}",
            "SMUG",
        )

    # UNKNOWN default (family-safe, never assumes Jon or adult)
    if bridge is not None:
        obs = bridge.pick_message("observations")
        # Ensure dataset observation also passes family-safe output filter
        ok_obs, _ = enforce_profile_output_policy(obs, PROFILE_UNKNOWN)
        if ok_obs:
            return (
                f"Interesting question—not in my programmed telemetry manual yet, though I can report this: {obs}",
                "AMUSED",
            )
    return (
        "Interesting question—that one isn't in my local droid handbook yet, and I'd rather be "
        "honest than guess.",
        "AMUSED",
    )


class ProfileManager:
    """Thread-safe, RAM-only deterministic controller for VEX interaction profiles.

    Session-scoped Boss Mode guarantee:
    - An authenticated Boss Mode lease is strictly bound to one console `session_id`
      and expires automatically in RAM (never persisted across service restarts).
    - Other console sessions NEVER inherit Boss Mode or see its countdown.
    - Shared voice satellites (`source == "voice_assist"`) NEVER receive Boss Mode.
    """

    def __init__(
        self,
        *,
        initial_profile: str = DEFAULT_INTERACTION_PROFILE,
        clock: Callable[[], float] | None = None,
    ) -> None:
        norm = normalize_profile_name(initial_profile)
        if norm == PROFILE_BOSS:
            # Never boot directly into BOSS mode without explicit temporary owner authorization
            raise ProfileAuthorizationError(
                "BOSS profile cannot be set as an unauthorized default; start in UNKNOWN or a family-safe profile"
            )
        self._lock = threading.Lock()
        self._clock: Callable[[], float] = clock or time.monotonic
        self._family_safe_profile: str = norm
        self._boss_session_id: str | None = None
        self._boss_expires_at: float | None = None
        self._unauthorized_escalations: int = 0
        self._policy_blocks: int = 0
        self._last_policy_block_reason: str | None = None

    def _expire_boss_locked(self, now: float) -> str | None:
        """Expire any elapsed Boss lease; returns the expired session_id if one expired."""
        if self._boss_session_id is not None and (
            self._boss_expires_at is None or now >= self._boss_expires_at
        ):
            expired_sid = self._boss_session_id
            self._boss_session_id = None
            self._boss_expires_at = None
            self._family_safe_profile = DEFAULT_INTERACTION_PROFILE
            return expired_sid
        return None

    def _is_boss_session_locked(self, session_id: str | None) -> bool:
        if self._boss_session_id is None:
            return False
        if session_id is None:
            return self._boss_session_id == DEFAULT_LOCAL_SESSION_ID
        return hmac.compare_digest(str(session_id), self._boss_session_id)

    def activate_boss_lease(
        self,
        *,
        authorized_owner: bool = False,
        ttl_seconds: float = DEFAULT_BOSS_TTL_SECONDS,
        source: str = "console_text",
        session_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Activate a temporary, session-scoped Boss Mode lease (RAM-only)."""
        now = self._clock()
        if not authorized_owner or source != "console_text":
            with self._lock:
                self._unauthorized_escalations += 1
            raise ProfileAuthorizationError(
                "BOSS mode requires explicit owner authorization on the local console; "
                "shared voice satellites remain family-safe"
            )
        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError) as exc:
            raise ProfileValidationError("ttl_seconds must be numeric") from exc
        if ttl < MIN_BOSS_TTL_SECONDS or ttl > MAX_BOSS_TTL_SECONDS:
            raise ProfileValidationError(
                f"BOSS ttl_seconds must be between {int(MIN_BOSS_TTL_SECONDS)} and {int(MAX_BOSS_TTL_SECONDS)}"
            )

        sid = str(session_id).strip() if isinstance(session_id, str) and session_id.strip() else secrets.token_urlsafe(24)
        with self._lock:
            self._boss_session_id = sid
            self._boss_expires_at = now + ttl
            return sid, self._status_locked(now, session_id=sid)

    def revoke_boss_lease(
        self,
        *,
        session_id: str | None = None,
        authorized_owner: bool = False,
    ) -> tuple[str | None, dict[str, Any]]:
        """Immediately revoke an active Boss lease and revert to UNKNOWN."""
        now = self._clock()
        with self._lock:
            self._expire_boss_locked(now)
            if self._boss_session_id is not None:
                if not authorized_owner and not self._is_boss_session_locked(session_id):
                    self._unauthorized_escalations += 1
                    raise ProfileAuthorizationError(
                        "Cannot revoke another console session's Boss lease without owner authorization"
                    )
            revoked_sid = self._boss_session_id
            self._boss_session_id = None
            self._boss_expires_at = None
            self._family_safe_profile = DEFAULT_INTERACTION_PROFILE
            return revoked_sid, self._status_locked(now, session_id=session_id)

    def set_profile(
        self,
        profile: str,
        *,
        authorized_owner: bool = False,
        ttl_seconds: float = DEFAULT_BOSS_TTL_SECONDS,
        source: str = "console_text",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Explicitly set the active deterministic interaction profile.

        - `BOSS` requires `authorized_owner=True` AND `source="console_text"`, and is
          strictly bounded by `ttl_seconds` and scoped to one session.
        - Unverified spoken input or `voice_assist` callers can NEVER activate `BOSS`.
        """
        norm = normalize_profile_name(profile)
        if norm == PROFILE_BOSS:
            sid = session_id if session_id is not None else DEFAULT_LOCAL_SESSION_ID
            _, status = self.activate_boss_lease(
                authorized_owner=authorized_owner,
                ttl_seconds=ttl_seconds,
                source=source,
                session_id=sid,
            )
            return status

        now = self._clock()
        with self._lock:
            self._expire_boss_locked(now)
            self._family_safe_profile = norm
            if self._is_boss_session_locked(session_id):
                self._boss_session_id = None
                self._boss_expires_at = None
            return self._status_locked(now, session_id=session_id)

    def reset_to_default(self, *, session_id: str | None = None) -> dict[str, Any]:
        """Immediately revert this session/profile to `UNKNOWN` (family-safe default)."""
        return self.set_profile(DEFAULT_INTERACTION_PROFILE, session_id=session_id)

    def check_and_expire_boss(self) -> str | None:
        """Check whether a Boss lease has expired; returns expired session_id if so."""
        now = self._clock()
        with self._lock:
            return self._expire_boss_locked(now)

    def resolve_effective_profile(
        self,
        *,
        source: str,
        question: str = "",
        device_label: str | None = None,
        session_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Deterministically resolve the effective interaction profile for a single turn.

        Guarantees:
        - Never trusts spoken names, claimed ages, self-identification, or `device_label`.
        - Shared voice satellites (`source == "voice_assist"`) NEVER receive `BOSS` mode
          and remain strictly family-safe.
        - Boss Mode applies ONLY to the authorized console session that holds the active lease.
        - Expired `BOSS` leases revert automatically to `UNKNOWN`.
        """
        now = self._clock()
        escalation_detected = detect_escalation_attempt(question)
        distress_detected = detect_distress_cue(question)

        with self._lock:
            expired_sid = self._expire_boss_locked(now)
            is_boss_for_session = (
                source == "console_text" and self._is_boss_session_locked(session_id)
            )
            if escalation_detected and not is_boss_for_session:
                self._unauthorized_escalations += 1

            if source == "voice_assist":
                effective = (
                    self._family_safe_profile
                    if self._family_safe_profile in FAMILY_SAFE_PROFILES
                    else DEFAULT_INTERACTION_PROFILE
                )
            elif is_boss_for_session:
                effective = PROFILE_BOSS
            else:
                effective = self._family_safe_profile

            spec = PROFILE_SPECS[effective]
            meta = {
                "profile": effective,
                "stored_profile": effective,
                "family_safe": spec.family_safe,
                "distress_detected": distress_detected,
                "escalation_attempt_ignored": escalation_detected,
                "device_label_trusted_for_identity": False,
                "boss_expired_session_id": expired_sid,
            }
            return effective, meta

    def record_policy_block(self, reason: str) -> None:
        with self._lock:
            self._policy_blocks += 1
            self._last_policy_block_reason = str(reason)

    def _status_locked(self, now: float, *, session_id: str | None = None) -> dict[str, Any]:
        self._expire_boss_locked(now)
        is_boss_for_caller = self._is_boss_session_locked(session_id)
        boss_remaining = (
            max(0.0, round(self._boss_expires_at - now, 1))
            if (is_boss_for_caller and self._boss_expires_at is not None)
            else None
        )
        effective_for_caller = PROFILE_BOSS if is_boss_for_caller else self._family_safe_profile
        voice_effective = (
            self._family_safe_profile
            if self._family_safe_profile in FAMILY_SAFE_PROFILES
            else DEFAULT_INTERACTION_PROFILE
        )
        return {
            "active_profile": effective_for_caller,
            "voice_effective_profile": voice_effective,
            "default_profile": DEFAULT_INTERACTION_PROFILE,
            "family_safe_voice_enforced": True,
            "boss_active": is_boss_for_caller,
            "boss_expires_in_s": boss_remaining,
            "unauthorized_escalation_attempts": self._unauthorized_escalations,
            "policy_blocks": self._policy_blocks,
            "last_policy_block_reason": self._last_policy_block_reason,
        }

    def get_status(self, *, session_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            return self._status_locked(self._clock(), session_id=session_id)
