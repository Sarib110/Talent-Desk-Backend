from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from talentdesk.application.assistant.models import ChatContext, ChatResponse
from talentdesk.application.local_hiring.decisions import SCREENER_PANEL_ONLY
from talentdesk.application.ports.llm import language_model, model_name, response_text
from talentdesk.application.ports.persistence import database
from talentdesk.application.prompts import CHAT_COPILOT_SYSTEM_PROMPT
from talentdesk.config import OWNER_ID
from talentdesk.domain.local_hiring.mapping import applicant_oracle_state

logger = logging.getLogger("talentdesk.application.assistant.copilot")

_ACTION_RE = re.compile(r"ACTION:\s*([a-zA-Z0-9_]+)\s*PAYLOAD:\s*")
_SUGGESTIONS_RE = re.compile(r"SUGGESTIONS:\s*")

_QUESTION_HINTS = (
    "?",
    "؟",
    "what",
    "which",
    "who",
    "how",
    "why",
    "tell me",
    "list",
    "show me",
    "summarize",
    "ما ",
    "من ",
    "كم ",
    "اشرح",
)


def _is_question(msg: str) -> bool:
    low = msg.strip().lower()
    return any(low.startswith(h) or (h in ("?", "؟") and h in low) for h in _QUESTION_HINTS)


def _parse_action(raw_reply: str) -> Tuple[str, Optional[str], Optional[Dict[str, Any]]]:
    m = _ACTION_RE.search(raw_reply)
    if not m:
        return raw_reply, None, None
    payload = None
    end = m.end()
    try:
        payload, consumed = json.JSONDecoder().raw_decode(raw_reply[m.end() :])
        end = m.end() + consumed
    except ValueError:
        pass
    clean = (raw_reply[: m.start()] + raw_reply[end:]).strip()
    return clean, m.group(1), payload if isinstance(payload, dict) else None


def _parse_suggestions(raw_reply: str) -> Tuple[str, List[str]]:
    m = _SUGGESTIONS_RE.search(raw_reply)
    if not m:
        return raw_reply, []
    try:
        items, consumed = json.JSONDecoder().raw_decode(raw_reply[m.end() :])
    except ValueError:
        return raw_reply[: m.start()].rstrip(), []
    clean = (raw_reply[: m.start()] + raw_reply[m.end() + consumed :]).strip()
    if isinstance(items, list):
        return clean, [s.strip() for s in items if isinstance(s, str) and s.strip()][:4]
    return clean, []


def _default_suggestions(ctx: ChatContext, resolved: Dict[str, Any]) -> List[str]:
    is_ar = ctx.language == "ar"
    if resolved.get("cv"):
        cv = resolved["cv"]
        return (
            [
                f"اعتماد ملف {cv['candidate']}",
                "ما هي الحقول التي تحتاج مراجعة؟",
                "ظلل قسم الخبرات في السيرة الذاتية",
                "قارن مع المرشحين الآخرين في الدفعة",
            ]
            if is_ar
            else [
                f"Mark {cv['candidate']} as completed",
                "Which fields need review?",
                "Highlight the experience section",
                "Compare with other candidates in this batch",
            ]
        )
    if resolved.get("applicant"):
        app = resolved["applicant"]
        return (
            [
                f"لخص طلب {app['name']}",
                "ما هي المستندات الناقصة أو المعلقة؟",
                "لخص سبب درجة المطابقة",
                "عرض بقية المتقدمين للمراجعة",
            ]
            if is_ar
            else [
                f"Summarize {app['name']}'s application",
                "Which attachments need review?",
                "Why did they get this match score?",
                "Show other applicants needing review",
            ]
        )
    if resolved.get("onboarding"):
        cand = resolved["onboarding"]
        return (
            [
                f"ما الذي ينقص ملف {cand['nameEn']}؟",
                "ما هي المستندات المتبقية؟",
                "هل توجد اختلافات مع بيانات أوراكل؟",
                "عرض المرشحين المتأخرين",
            ]
            if is_ar
            else [
                f"What is missing for {cand['nameEn']}?",
                "Which onboarding documents are pending?",
                "Are there any differences with Oracle's data?",
                "Show overdue new hires",
            ]
        )
    return (
        [
            "ما الذي يحتاج إلى مراجعة الآن؟",
            "اعرض السير الذاتية التي تحتاج مراجعة",
            "ما هي قرارات الفرز التي تنتظر المراجعة؟",
            "عرض ملفات التهيئة المتأخرة",
        ]
        if is_ar
        else [
            "What needs review right now?",
            "Show CVs needing review",
            "Which screening verdicts wait for review?",
            "List overdue onboarding profiles",
        ]
    )


def _pad_suggestions(suggestions: List[str], ctx: ChatContext, resolved: Dict[str, Any]) -> List[str]:
    defaults = _default_suggestions(ctx, resolved)
    out = list(dict.fromkeys(s for s in suggestions if s))
    for d in defaults:
        if len(out) >= 4:
            break
        if d not in out:
            out.append(d)
    return out[:4]


def _resolve_focus_target(summary: Dict[str, Any], ctx: ChatContext, history: List[Dict[str, Any]]) -> Dict[str, Any]:
    resolved: Dict[str, Any] = {
        "batch_id": ctx.batch_id,
        "cv_id": ctx.cv_id,
        "job_id": ctx.job_id,
        "applicant_id": ctx.applicant_id,
        "candidate_id": ctx.candidate_id,
        "cv": None,
        "batch": None,
        "job": None,
        "applicant": None,
        "onboarding": None,
    }

    needles: List[str] = []
    if ctx.focus:
        if ctx.focus.title:
            needles.append(ctx.focus.title.lower())
        if ctx.focus.text:
            needles.append(ctx.focus.text.lower())
    if ctx.quote:
        needles.append(ctx.quote.lower())
    for h in reversed(history[-4:]):
        if h.get("content"):
            needles.append(str(h["content"]).lower())

    if resolved["batch_id"]:
        for b in summary["cvExtractionBatches"]:
            if b["id"] == resolved["batch_id"]:
                resolved["batch"] = b
                if resolved["cv_id"]:
                    resolved["cv"] = next((c for c in b.get("cvsList", []) if c["id"] == resolved["cv_id"]), None)
                break

    if resolved["job_id"]:
        for j in summary["localHiringJobs"]:
            if j["id"] == resolved["job_id"]:
                resolved["job"] = j
                if resolved["applicant_id"]:
                    resolved["applicant"] = next(
                        (a for a in j.get("applicants", []) if a["id"] == resolved["applicant_id"]), None
                    )
                break

    if resolved["candidate_id"]:
        resolved["onboarding"] = next(
            (c for c in summary["onboardingCandidates"] if c["id"] == resolved["candidate_id"]),
            None,
        )

    for needle in needles:
        if not resolved["cv"]:
            for b in summary["cvExtractionBatches"]:
                for c in b.get("cvsList", []):
                    if (
                        c["cvName"].lower() in needle
                        or c["candidate"].lower() in needle
                        or needle in c["cvName"].lower()
                    ):
                        resolved["batch"] = b
                        resolved["batch_id"] = b["id"]
                        resolved["cv"] = c
                        resolved["cv_id"] = c["id"]
                        break
                if resolved["cv"]:
                    break

        if not resolved["applicant"]:
            for j in summary["localHiringJobs"]:
                for a in j.get("applicants", []):
                    if a["name"].lower() in needle or a["civilId"] in needle:
                        resolved["job"] = j
                        resolved["job_id"] = j["id"]
                        resolved["applicant"] = a
                        resolved["applicant_id"] = a["id"]
                        break
                if resolved["applicant"]:
                    break

        if not resolved["onboarding"]:
            for c in summary["onboardingCandidates"]:
                if c["nameEn"].lower() in needle or c["oracleId"].lower() in needle or c["nameAr"] in needle:
                    resolved["onboarding"] = c
                    resolved["candidate_id"] = c["id"]
                    break

    return resolved


def _focus_block(ctx: ChatContext, resolved: Dict[str, Any]) -> str:
    parts: List[str] = []
    if ctx.focus and (ctx.focus.title or ctx.focus.text):
        parts.append(
            f'<focused_section title="{(ctx.focus.title or "").replace(chr(34), chr(39))}" kind="{ctx.focus.kind or ""}">\n'
            f"{ctx.focus.text or ''}\n"
            f"</focused_section>"
        )
    if ctx.quote:
        parts.append(f"<selected_quote>\n{ctx.quote}\n</selected_quote>")
    if resolved.get("cv"):
        parts.append(
            f'<resolved_cv_record batch_id="{resolved["batch_id"]}">\n{json.dumps(resolved["cv"])}\n</resolved_cv_record>'
        )
    if resolved.get("applicant"):
        parts.append(
            f'<resolved_applicant_record job_id="{resolved["job_id"]}">\n{json.dumps(resolved["applicant"])}\n</resolved_applicant_record>'
        )
    if resolved.get("onboarding"):
        parts.append(
            f"<resolved_onboarding_record>\n{json.dumps(resolved['onboarding'])}\n</resolved_onboarding_record>"
        )
    return "\n".join(parts)


oracle_state = applicant_oracle_state


def _find_applicant(summary: Dict[str, Any], job_id: str, applicant_id: str) -> Optional[Dict[str, Any]]:
    for job in summary.get("localHiringJobs") or []:
        if job.get("id") == job_id:
            return next((a for a in job.get("applicants") or [] if a.get("id") == applicant_id), None)
    return None


def approve_reply(app: Optional[Dict[str, Any]], job_id: str, payload: Dict[str, Any]) -> str:
    who = f"**{app['name']}** (`{app['id']}`)" if app else f"`{payload.get('applicant_id')}`"
    oracle = payload.get("oracle")
    if oracle is None:
        if payload.get("approved"):
            return f"Approved {who} in the app for job `{job_id}`. Nothing was sent to Oracle: this applicant is not in Oracle."
        return f"Could not approve {who}: the applicant was not found in job `{job_id}`."
    return f"Nothing was sent to Oracle for {who}. {oracle.get('note') or ''}".strip()


async def _execute_action(
    action_type: Optional[str],
    payload: Optional[Dict[str, Any]],
    resolved: Dict[str, Any],
    owner_user_id: str = OWNER_ID,
    requested_by: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if not action_type:
        return payload
    p = dict(payload or {})

    if action_type == "confirm_cv_profile":
        batch_id = p.get("batch_id") or resolved.get("batch_id")
        cv_id = p.get("cv_id") or resolved.get("cv_id")
        updated = await database.confirm_cv_profile(batch_id, cv_id, owner_user_id=owner_user_id)
        p["batch_id"] = batch_id
        p["cv_id"] = cv_id
        p["completed"] = bool(updated)
        return p

    if action_type == "approve_applicant":
        job_id = p.get("job_id") or resolved.get("job_id")
        applicant_id = p.get("applicant_id") or resolved.get("applicant_id")
        p["job_id"] = job_id
        p["applicant_id"] = applicant_id
        current = await database.get_applicant(job_id, applicant_id, owner_user_id=owner_user_id)
        if current is not None and current.get("source") == "koc":
            p["approved"] = False
            p["oracle"] = {"badge": None, "note": SCREENER_PANEL_ONLY, "httpStatus": 409}
            return p
        updated = await database.approve_applicant(job_id, applicant_id, owner_user_id=owner_user_id)
        p["approved"] = bool(updated)
        return p

    if action_type == "push_to_oracle":
        from talentdesk.application.onboarding import ORACLE_PUSH_NOTE

        p["candidate_id"] = p.get("candidate_id") or resolved.get("candidate_id")
        p["pushed"] = False
        p["note"] = ORACLE_PUSH_NOTE
        return p

    return p


async def _try_deterministic_intent(
    message: str,
    ctx: ChatContext,
    resolved: Dict[str, Any],
    owner_user_id: str = OWNER_ID,
    requested_by: Optional[str] = None,
) -> Optional[ChatResponse]:
    low = message.strip().lower()

    for sec in ("personal", "experience", "education", "skills"):
        if ("highlight" in low or "locate" in low or "show section" in low or "ظلل" in low) and sec in low:
            return ChatResponse(
                reply=f"Highlighting the **{sec}** section in the document viewer.",
                intent="action",
                action_type="highlight_section",
                action_payload={"section_id": sec},
                suggestions=_pad_suggestions([], ctx, resolved),
            )

    is_mark_complete = bool(
        re.search(r"\b(mark|set|confirm|complete|approve)\b.*\b(complete|completed|done|profile|cv|it|this)\b", low)
        or any(k in low for k in ("اعتماد", "تأكيد", "اكتمال"))
    )
    is_push_oracle = any(k in low for k in ("send to oracle", "push to oracle", "approve and send", "أوراكل"))

    if not _is_question(message) and (is_mark_complete or is_push_oracle):
        if resolved.get("cv"):
            bid = resolved["batch_id"]
            cv = resolved["cv"]
            payload = await _execute_action(
                "confirm_cv_profile", {"batch_id": bid, "cv_id": cv["id"]}, resolved, owner_user_id
            )
            return ChatResponse(
                reply=f"Marked **{cv['candidate']}** (`{cv['cvName']}`) in batch `{bid}` as **Completed** ({cv['totalFields']}/{cv['totalFields']} fields confirmed).",
                intent="action",
                action_type="confirm_cv_profile",
                action_payload=payload,
                suggestions=_pad_suggestions([], ctx, resolved),
            )

        if resolved.get("applicant"):
            jid = resolved["job_id"]
            app = resolved["applicant"]
            payload = await _execute_action(
                "approve_applicant", {"job_id": jid, "applicant_id": app["id"]}, resolved, owner_user_id, requested_by
            )
            return ChatResponse(
                reply=approve_reply(app, jid, payload or {}),
                intent="action",
                action_type="approve_applicant",
                action_payload=payload,
                suggestions=_pad_suggestions([], ctx, resolved),
            )

        if resolved.get("onboarding"):
            cand = resolved["onboarding"]
            payload = await _execute_action("push_to_oracle", {"candidate_id": cand["id"]}, resolved, owner_user_id)
            return ChatResponse(
                reply=f"The onboarding profile of **{cand['nameEn']}** was not sent: {payload['note']}",
                intent="action",
                action_type="push_to_oracle",
                action_payload=payload,
                suggestions=_pad_suggestions([], ctx, resolved),
            )

    return None


async def handle_chat_turn(
    session_id: str,
    message: str,
    ctx: ChatContext,
    owner_user_id: str = OWNER_ID,
    requested_by: Optional[str] = None,
) -> ChatResponse:
    history = await database.get_chat_history(session_id, limit=12, owner_user_id=owner_user_id)
    summary = await database.get_dashboard_summary(owner_user_id, viewer=requested_by)
    resolved = _resolve_focus_target(summary, ctx, history)

    user_stored_msg = f"[Focus: {ctx.focus.title}] {message}" if (ctx.focus and ctx.focus.title) else message
    await database.save_chat_message(session_id, "user", user_stored_msg, owner_user_id=owner_user_id)

    fast = await _try_deterministic_intent(
        message, ctx, resolved, owner_user_id=owner_user_id, requested_by=requested_by
    )
    if fast:
        await database.save_chat_message(
            session_id, "assistant", fast.reply, fast.action_type, fast.action_payload, owner_user_id=owner_user_id
        )
        return fast

    compact_context = {
        "active_context": ctx.model_dump(),
        "batches_summary": [
            {
                "id": b["id"],
                "batchName": b["batchName"],
                "status": b["status"],
                "cvs": [
                    {
                        "id": c["id"],
                        "cvName": c["cvName"],
                        "candidate": c["candidate"],
                        "status": c["status"],
                        "extractedFields": c["extractedFields"],
                        "totalFields": c["totalFields"],
                    }
                    for c in b.get("cvsList", [])
                ],
            }
            for b in summary["cvExtractionBatches"]
        ],
        "local_hiring_summary": [
            {
                "id": j["id"],
                "referenceCode": j["referenceCode"],
                "applicants": [
                    {
                        "id": a["id"],
                        "name": a["name"],
                        "aiMatchStatus": a["aiMatchStatus"],
                        "aiMatchPercent": a["aiMatchPercent"],
                        "oracleSyncStatus": a["oracleSyncStatus"],
                        **oracle_state(a),
                    }
                    for a in j["applicants"]
                ],
            }
            for j in summary["localHiringJobs"]
        ],
        "onboarding_summary": [
            {
                "id": c["id"],
                "nameEn": c["nameEn"],
                "oracleId": c["oracleId"],
                "status": c["status"],
                "pushedAt": c["pushedAt"],
            }
            for c in summary["onboardingCandidates"]
        ],
    }

    focus_xml = _focus_block(ctx, resolved)
    lc_messages: List[Any] = [SystemMessage(content=CHAT_COPILOT_SYSTEM_PROMPT)]
    for h in history:
        if h["role"] == "user":
            lc_messages.append(HumanMessage(content=h["content"]))
        else:
            lc_messages.append(AIMessage(content=h["content"]))

    prompt_body = f"LIVE DATA:\n{json.dumps(compact_context)}"
    if focus_xml:
        prompt_body += f"\n\n{focus_xml}"
    prompt_body += f"\n\nUSER MESSAGE:\n{message}"
    lc_messages.append(HumanMessage(content=prompt_body))

    try:
        llm = language_model()
        model = llm.chat_model(model=model_name(), temperature=0.2)
        resp = await asyncio.to_thread(model.invoke, lc_messages)
        raw_reply = response_text(resp)
        clean_reply, suggestions = _parse_suggestions(raw_reply)
        clean_reply, action_type, action_payload = _parse_action(clean_reply)
        executed_payload = await _execute_action(
            action_type, action_payload, resolved, owner_user_id=owner_user_id, requested_by=requested_by
        )
        if action_type == "approve_applicant" and executed_payload:
            jid, aid = executed_payload.get("job_id"), executed_payload.get("applicant_id")
            clean_reply = approve_reply(_find_applicant(summary, jid, aid), jid, executed_payload)
        result = ChatResponse(
            reply=clean_reply or "Done.",
            intent="action" if action_type else "qa",
            action_type=action_type,
            action_payload=executed_payload,
            suggestions=_pad_suggestions(suggestions, ctx, resolved),
        )
    except Exception as exc:
        logger.warning("LLM chat fallback used: %s", exc)
        if resolved.get("cv"):
            cv = resolved["cv"]
            fallback_reply = (
                f"**{cv['candidate']}** (`{cv['cvName']}`)\n"
                f"- **Status:** {cv['status']}\n"
                f"- **Title:** {cv['title']} ({cv['experienceYears']} yrs experience)\n"
                f"- **Extracted Fields:** {cv['extractedFields']} / {cv['totalFields']} (Confidence: {cv.get('confidence') or 'N/A'}%)\n"
                f"- **Skills:** {cv['skills']}"
            )
        elif resolved.get("applicant"):
            from talentdesk.application.assistant.applicant_chat import screening_status

            app = resolved["applicant"]
            oracle_note = oracle_state(app).get("oracleNote")
            fallback_reply = (
                f"**{app['name']}** (Civil ID: `{app['civilId']}`)\n"
                f"- **AI match:** {app['aiMatchPercent']}% ({app['aiMatchStatus']})\n"
                f"- **Status:** {screening_status(app)}" + (f" ({oracle_note})" if oracle_note else "") + "\n"
                f"- **Documents:** {app['attachedCount']} / {app['totalAttachments']} intact"
            )
        elif resolved.get("onboarding"):
            cand = resolved["onboarding"]
            done_docs = sum(1 for d in cand.get("documents", []) if d.get("state") == "completed")
            fallback_reply = (
                f"**{cand['nameEn']}** (`{cand['oracleId']}`)\n"
                f"- **Position:** {cand['position']} · **Status:** {cand['status']}\n"
                f"- **Documents:** {done_docs} / {len(cand.get('documents', []))}"
            )
        else:
            fallback_reply = "I can answer questions about the focused CV, applicant, or onboarding candidate, or execute actions like marking a profile completed or highlighting a CV section."

        result = ChatResponse(
            reply=fallback_reply,
            intent="qa",
            suggestions=_pad_suggestions([], ctx, resolved),
        )

    await database.save_chat_message(
        session_id, "assistant", result.reply, result.action_type, result.action_payload, owner_user_id=owner_user_id
    )
    return result
