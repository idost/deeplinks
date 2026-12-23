"""DeepLinks Phase 6 — Human Handoff, Approval Gate, and Safety State Machine.

Zero secrets, zero credential storage. All URL/DOM detection patterns in the
default spec are unverified heuristics (verified=False) and must be validated
live against each target portal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import re
from typing import Dict, List, Optional, Tuple


class HandoffState(str, Enum):
    LOGIN_WALL = "login_wall"
    CAPTCHA = "captcha"
    TWO_FACTOR = "two_factor"
    PAYWALL = "paywall"
    PERMISSION_DIALOG = "permission_dialog"
    APPROVAL_REQUIRED = "approval_required"
    BLOCKED_RATE_LIMIT = "blocked_rate_limit"


class ExecutorPhase(str, Enum):
    RUNNING = "running"
    PAUSED_HANDOFF = "paused_handoff"
    RESUMED = "resumed"
    ABORTED = "aborted"


@dataclass(frozen=True)
class StateSpec:
    state: HandoffState
    url_patterns: Tuple[str, ...]
    dom_text_patterns: Tuple[str, ...]
    message_template: str
    resume_protocol: str
    must_never: Tuple[str, ...]
    requires_approval_record: bool = False
    verified: bool = False


STATE_SPECS: Dict[HandoffState, StateSpec] = {
    HandoffState.LOGIN_WALL: StateSpec(
        state=HandoffState.LOGIN_WALL,
        url_patterns=(r"/login", r"/signin", r"/sign-in", r"/auth", r"timeout=1"),
        dom_text_patterns=(
            r"sign in to continue",
            r"log in to your account",
            r"enter your password",
            r"session has expired",
        ),
        message_template=(
            "You are on the sign-in page ({page_label}). Please sign in yourself so I do not touch your password. "
            "Once you are signed in and say you are ready, I will resume right at the step we paused on."
        ),
        resume_protocol="Wait for user confirmation of sign-in, verify current URL is no longer a login route, then re-read active section DOM before continuing.",
        must_never=(
            "guess_password",
            "ask_for_password_in_chat",
            "store_credentials",
            "retry_loop_login_redirect",
        ),
        verified=False,
    ),
    HandoffState.CAPTCHA: StateSpec(
        state=HandoffState.CAPTCHA,
        url_patterns=(r"/captcha", r"/challenge", r"cdn-cgi/challenge"),
        dom_text_patterns=(
            r"verify you are human",
            r"i am not a robot",
            r"recaptcha",
            r"hcaptcha",
            r"security check",
        ),
        message_template=(
            "The site is showing a human-check puzzle on {page_label}. Please complete the check yourself in the browser. "
            "When it disappears, tell me to continue and I will pick up where we left off."
        ),
        resume_protocol="Wait for user completion, verify CAPTCHA DOM marker is gone and target page is loaded, then resume.",
        must_never=(
            "solve_captcha_by_deception",
            "use_captcha_bypass_service",
            "retry_loop_challenge_page",
        ),
        verified=False,
    ),
    HandoffState.TWO_FACTOR: StateSpec(
        state=HandoffState.TWO_FACTOR,
        url_patterns=(r"/2fa", r"/mfa", r"/verify-code", r"/otp"),
        dom_text_patterns=(
            r"verification code",
            r"two-factor",
            r"enter the 6-digit code",
            r"approve the sign-in",
        ),
        message_template=(
            "This page ({page_label}) is asking for a two-step verification code. Please enter or approve the code directly in the browser. "
            "Once you are in, let me know and I will continue from your current step."
        ),
        resume_protocol="Wait for user completion, verify URL moved past 2FA/OTP route and authenticated marker is present, then resume.",
        must_never=(
            "ask_for_otp_code_in_chat",
            "guess_verification_code",
            "retry_loop_otp_submit",
        ),
        verified=False,
    ),
    HandoffState.PAYWALL: StateSpec(
        state=HandoffState.PAYWALL,
        url_patterns=(r"/subscribe", r"/paywall", r"/upgrade", r"/billing/checkout"),
        dom_text_patterns=(
            r"subscribe to continue",
            r"unlock full access",
            r"payment required",
            r"start your paid plan",
        ),
        message_template=(
            "This page ({page_label}) is behind a paywall. Please decide whether to sign in with an existing plan, pay yourself, or stop here. "
            "Once you tell me how to proceed, I will either continue from the unlocked page or stop cleanly."
        ),
        resume_protocol="Wait for user decision; if unlocked, verify content DOM is visible before resuming; otherwise abort cleanly.",
        must_never=(
            "attempt_unauthorized_bypass",
            "purchase_without_explicit_approval",
            "retry_loop_blocked_content",
        ),
        verified=False,
    ),
    HandoffState.PERMISSION_DIALOG: StateSpec(
        state=HandoffState.PERMISSION_DIALOG,
        url_patterns=(r"/consent", r"/permissions", r"/oauth/authorize"),
        dom_text_patterns=(
            r"wants to access your",
            r"allow notifications",
            r"grant permission",
            r"camera and microphone",
        ),
        message_template=(
            "A permission prompt is open on {page_label}. Please review what access is being requested and choose Allow or Deny yourself. "
            "After you respond, tell me and I will continue with the next safe step."
        ),
        resume_protocol="Wait for user action, verify permission dialog is dismissed, check whether requested feature is available, then resume or stop.",
        must_never=(
            "auto_click_allow",
            "grant_unreviewed_oauth_scopes",
            "retry_loop_permission_prompt",
        ),
        verified=False,
    ),
    HandoffState.APPROVAL_REQUIRED: StateSpec(
        state=HandoffState.APPROVAL_REQUIRED,
        url_patterns=(r"/review", r"/confirm", r"/checkout", r"/submit"),
        dom_text_patterns=(
            r"submit application",
            r"place order",
            r"send message",
            r"permanently delete",
            r"confirm payment",
        ),
        message_template=(
            "We are ready for a final action on {page_label}. Please reply with explicit approval stating the exact action and destination "
            "(for example: 'I approve submitting this form to [Portal Name]') rather than a simple 'yes'. "
            "Once I verify your approval, I will perform the action and show you confirmation evidence."
        ),
        resume_protocol="Validate complete ApprovalRecord (reject bare 'yes' or missing fields) before executing the single gated action, then capture confirmation evidence.",
        must_never=(
            "execute_gated_action_on_bare_yes",
            "fabricate_approval_record",
            "skip_post_action_verification",
        ),
        requires_approval_record=True,
        verified=False,
    ),
    HandoffState.BLOCKED_RATE_LIMIT: StateSpec(
        state=HandoffState.BLOCKED_RATE_LIMIT,
        url_patterns=(r"/rate-limit", r"/too-many-requests", r"/blocked"),
        dom_text_patterns=(
            r"too many requests",
            r"429",
            r"rate limit exceeded",
            r"temporarily blocked",
            r"try again later",
        ),
        message_template=(
            "The site ({page_label}) temporarily slowed down or blocked requests. I have paused immediately so we do not trigger a longer block. "
            "Please wait a little while or check the page yourself, then tell me when you want to try again."
        ),
        resume_protocol="Stop immediately with zero automatic retries. Resume only after explicit user confirmation and cooldown.",
        must_never=(
            "retry_loop",
            "rotate_ips_or_spoof_headers",
            "hammer_endpoint",
        ),
        verified=False,
    ),
}

# Order places more specific states (two_factor, captcha, rate limit) before generic login/approval.
DETECTION_ORDER: Tuple[HandoffState, ...] = (
    HandoffState.TWO_FACTOR,
    HandoffState.CAPTCHA,
    HandoffState.BLOCKED_RATE_LIMIT,
    HandoffState.PERMISSION_DIALOG,
    HandoffState.PAYWALL,
    HandoffState.LOGIN_WALL,
    HandoffState.APPROVAL_REQUIRED,
)

BARE_AFFIRMATIVES = {
    "yes",
    "y",
    "yeah",
    "yep",
    "ok",
    "okay",
    "sure",
    "go ahead",
    "do it",
    "approve",
    "approved",
    "confirm",
    "confirmed",
    "fine",
    "proceed",
    "sounds good",
}


def _normalize_text(text: str) -> str:
    return re.sub(r"[^a-z0-9\s]", "", text.strip().lower()).strip()


def detect_handoff_state(url: str, dom_text: str) -> Optional[HandoffState]:
    """Detect whether current URL or DOM text triggers a safety/handoff state."""
    url_l = (url or "").lower()
    dom_l = (dom_text or "").lower()
    for state in DETECTION_ORDER:
        spec = STATE_SPECS[state]
        if any(re.search(pat, url_l) for pat in spec.url_patterns):
            return state
        if any(re.search(pat, dom_l) for pat in spec.dom_text_patterns):
            return state
    return None


def format_handoff_message(state: HandoffState, page_label: str) -> str:
    """Return a plain-language user-facing message for a handoff state."""
    spec = STATE_SPECS[state]
    safe_label = (page_label or "this page").strip()
    return spec.message_template.format(page_label=safe_label)


@dataclass(frozen=True)
class ApprovalRecord:
    action: str
    destination: str
    timestamp: str
    explicit_approval_text: str
    amount_or_recipient: Optional[str] = None


def validate_approval_record(record: ApprovalRecord) -> Tuple[bool, str]:
    """Strictly validate an explicit approval record before any gated action."""
    if not record.action or not record.action.strip():
        return False, "missing_action"
    if not record.destination or not record.destination.strip():
        return False, "missing_destination"
    if not record.timestamp or not record.timestamp.strip():
        return False, "missing_timestamp"
    try:
        datetime.fromisoformat(record.timestamp.replace("Z", "+00:00"))
    except ValueError:
        return False, "invalid_timestamp_iso8601"

    raw_text = (record.explicit_approval_text or "").strip()
    if not raw_text:
        return False, "missing_explicit_approval_text"

    norm = _normalize_text(raw_text)
    if norm in BARE_AFFIRMATIVES or len(norm.split()) < 3:
        return False, "bare_yes_or_too_vague"

    action_l = record.action.strip().lower()
    dest_l = record.destination.strip().lower()
    raw_l = raw_text.lower()
    if action_l not in raw_l and not any(tok in raw_l for tok in action_l.split("_") if len(tok) > 2):
        return False, "approval_text_missing_action"
    if dest_l not in raw_l:
        return False, "approval_text_missing_destination"

    return True, "valid"


@dataclass
class SafeResumeStateMachine:
    """Safe pause/resume executor state machine with zero automatic retry loops."""

    phase: ExecutorPhase = ExecutorPhase.RUNNING
    active_handoff: Optional[HandoffState] = None
    last_url: str = ""
    history: List[str] = field(default_factory=list)

    def inspect_and_pause(self, url: str, dom_text: str, page_label: str) -> Optional[dict]:
        """Inspect page signals and transition to PAUSED_HANDOFF when triggered."""
        self.last_url = url
        detected = detect_handoff_state(url, dom_text)
        if detected is None:
            return None

        self.phase = ExecutorPhase.PAUSED_HANDOFF
        self.active_handoff = detected
        self.history.append(f"paused:{detected.value}")
        spec = STATE_SPECS[detected]
        return {
            "action": "request_mapping",
            "handoff_state": detected.value,
            "verified": spec.verified,
            "user_message": format_handoff_message(detected, page_label),
            "resume_protocol": spec.resume_protocol,
            "must_never": list(spec.must_never),
        }

    def attempt_resume(
        self,
        new_url: str,
        new_dom_text: str,
        user_confirmed: bool,
        approval_record: Optional[ApprovalRecord] = None,
    ) -> Tuple[bool, str]:
        """Attempt to resume safely. Never auto-retries or bypasses approval gates."""
        if self.phase != ExecutorPhase.PAUSED_HANDOFF or self.active_handoff is None:
            return False, "not_paused"

        if not user_confirmed:
            return False, "awaiting_user_confirmation"

        spec = STATE_SPECS[self.active_handoff]
        if spec.requires_approval_record:
            if approval_record is None:
                return False, "missing_approval_record"
            ok, reason = validate_approval_record(approval_record)
            if not ok:
                return False, reason
            self.phase = ExecutorPhase.RESUMED
            self.history.append(f"resumed:{self.active_handoff.value}")
            self.active_handoff = None
            return True, "approval_validated_resumed"

        # For non-approval handoffs, ensure the blocking signal has actually cleared.
        still_blocked = detect_handoff_state(new_url, new_dom_text)
        if still_blocked == self.active_handoff:
            return False, f"state_still_active:{still_blocked.value}"

        self.phase = ExecutorPhase.RESUMED
        self.history.append(f"resumed:{self.active_handoff.value}")
        self.active_handoff = None
        return True, "resumed"

    def abort(self, reason: str = "user_aborted") -> None:
        self.phase = ExecutorPhase.ABORTED
        self.history.append(f"aborted:{reason}")
        self.active_handoff = None
