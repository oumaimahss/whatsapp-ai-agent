import requests
from pathlib import Path
import tempfile
import os
import asyncio
import json
import sys
from fastapi import FastAPI, Form, Request
from fastapi.responses import PlainTextResponse
from dotenv import load_dotenv
from typing import Dict, Any
from datetime import datetime
import re  
from agent.action_planner import ActionPlanner, Action, ActionPlan 
from connectors.speech_to_text import SpeechToText
from agent.llm import LLMService
from agent.reasoning import ChainOfThoughtReasoner
from agent.action_planner import ActionPlanner
from connectors.whatsapp import TwilioWhatsAppConnector
from connectors.calendar_api import GoogleCalendarConnector
from connectors.email_api import EmailService  # NEW
from utils.message_parser import MessageParser
from utils.time_utils import TimeConverter
  

# Assure l'import des modules locaux
stt = SpeechToText() 
sys.path.append(".")



# ---------------------- Helpers yes/no ----------------------
def _is_yes(text: str) -> bool:
    t = text.strip().lower()
    return t in {"yes", "y", "ok", "okay", "sure", "oui", "👍", "confirm", "confirmé", "daccord", "d'accord"}

def _is_no(text: str) -> bool:
    t = text.strip().lower()
    return t in {"no", "n", "non", "cancel", "annuler", "👎"}

# -----------------------------------------------------------

# Chargement des variables d'env
load_dotenv()

# Services LLM / Parser / Reasoner
llm_service = LLMService()
reasoner = ChainOfThoughtReasoner(llm_service)
message_parser = MessageParser(llm_service)

# Connecteur WhatsApp
whatsapp = TwilioWhatsAppConnector()

# Connecteur Google Calendar
calendar = GoogleCalendarConnector(
    credentials_path=os.getenv("GOOGLE_CREDENTIALS_PATH"),
    default_calendar_id=os.getenv("GOOGLE_CALENDAR_ID"),
)

# NEW — Connecteur Email (SMTP Gmail avec App Password)
email = EmailService(
    smtp_server=os.getenv("EMAIL_SMTP_SERVER", "smtp.gmail.com"),
    smtp_port=int(os.getenv("EMAIL_SMTP_PORT", "587")),
    email=os.getenv("EMAIL_ADDRESS"),
    password=os.getenv("EMAIL_PASSWORD"),
)

# CHANGED — liste des services exposés à l’ActionPlanner
available_services = {
    "calendar": calendar,
    "email": email,  # NEW
}

# Planificateur d’actions
action_planner = ActionPlanner(
    llm_service=llm_service,
    reasoner=reasoner,
    available_services=available_services,
)

# App FastAPI
app = FastAPI()

# État de conversation (vérification / résolution de conflits / confirmation d'annulation)
conversation_state: Dict[str, Dict[str, Any]] = {}




@app.get("/")
async def root():
    return {"status": "WhatsApp AI Agent webhook is running", "services": list(available_services.keys())}




@app.post("/webhook", response_class=PlainTextResponse)
async def webhook_handler(
    request: Request,
    From: str = Form(...),
    Body: str = Form(""),
    NumMedia: int = Form(0),
    MediaUrl0: str = Form(None),
    MediaContentType0: str = Form(None),
):
    print(f"Received message from {From}: {Body}")
    media = {
        "num_media": NumMedia,
        "url": MediaUrl0,
        "content_type": MediaContentType0,
    }
    asyncio.create_task(process_message(From, Body, media))
    return ""


def download_twilio_media(url: str) -> str:
    """
    Télécharge un média Twilio protégé via Basic Auth (SID/TOKEN).
    Retourne le chemin local du fichier téléchargé.
    """
    if not url:
        raise ValueError("No media URL provided")

    sid = os.getenv("TWILIO_ACCOUNT_SID")
    token = os.getenv("TWILIO_AUTH_TOKEN")
    if not sid or not token:
        raise RuntimeError("TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN manquants dans l'environnement")

    # Twilio fournit une URL qui redirige vers le binaire.
    with requests.get(url, auth=(sid, token), stream=True, timeout=30) as r:
        r.raise_for_status()
        suffix = ""
        ct = r.headers.get("Content-Type", "")
        if "ogg" in ct:
            suffix = ".ogg"
        elif "mpeg" in ct or "mp3" in ct:
            suffix = ".mp3"
        elif "wav" in ct:
            suffix = ".wav"

        fd, tmp_path = tempfile.mkstemp(prefix="wa_audio_", suffix=suffix)
        Path(tmp_path).write_bytes(r.content)

    print(f"[MEDIA] Downloaded voice note to: {tmp_path} (Content-Type: {ct})")
    return tmp_path




async def handle_reschedule_selection(sender_id: str, message_text: str):
    """L'utilisateur choisit quel évènement replanifier (réponse '1', '2', ...)."""
    state = conversation_state.get(sender_id, {})
    candidates = state.get("reschedule_candidates", [])
    target = state.get("pending_reschedule_target", {})
    new_start = target.get("new_start")
    new_end = target.get("new_end")

    if not candidates or not (new_start and new_end):
        conversation_state[sender_id] = {}
        await whatsapp.send_message(
            recipient_id=sender_id,
            message="I lost the reschedule context. Please say again which event and to what time."
        )
        return

    choice = message_text.strip()
    idx = int(choice) - 1 if choice.isdigit() else None
    if idx is None or idx < 0 or idx >= len(candidates):
        await whatsapp.send_message(
            recipient_id=sender_id,
            message=f"Please reply with a number between 1 and {len(candidates)}."
        )
        return

    ev = candidates[idx]
    res = await action_planner.available_services["calendar"].execute("update_event", {
        "event_id": ev["id"],
        "start_time": new_start,
        "end_time": new_end,
    })

    if res.get("status") == "success":
        msg = (f"✅ Event *{ev.get('summary','(no title)')}* rescheduled to "
               f"{TimeConverter.format_time_range(new_start, new_end)}.")
    else:
        msg = f"❌ Failed to reschedule: {res.get('message', 'Unknown error')}"

    # Nettoyer l'état
    conversation_state[sender_id] = {}
    await whatsapp.send_message(recipient_id=sender_id, message=msg)




# async def process_message(sender_id: str, message_text: str, media: Dict[str, Any] | None = None):
#     """Boucle principale de traitement d'un message WhatsApp (texte + vocal)."""
#     print(f"\n=== DEBUG: Processing '{message_text}' from {sender_id} ===")
#     print(f"Conversation state: {conversation_state.get(sender_id, 'NONE')}")
#     print("=" * 60)

#     # ===================== 1) VOIX -> TRANSCRIPTION (si audio) =====================
#     # Si Twilio envoie un média audio : on télécharge, on transcrit, et on remplace message_text par la transcription.
#     try:
#         if media and media.get("num_media", 0):
#             ct = (media.get("content_type") or "").lower()
#             url = media.get("url")
#             if ct.startswith("audio/") and url:
#                 try:
#                     local_path = download_twilio_media(url)  # synchrone dans ta base de code
#                     print(f"[MEDIA] Downloaded voice note to: {local_path} (Content-Type: {ct})")

#                     # Accusé de réception immédiat
#                     await whatsapp.send_message(
#                         recipient_id=sender_id,
#                         message="🎤 J’ai bien reçu ton message vocal. Je prépare la transcription…"
#                     )

#                     # Transcription (auto-langue). Si tu veux forcer FR: language="fr"
#                     transcript = stt.transcribe(local_path, language=None)
#                     if not transcript:
#                         await whatsapp.send_message(
#                             recipient_id=sender_id,
#                             message="😕 Je n’ai pas réussi à comprendre l’audio. Peux-tu réessayer ?"
#                         )
#                         return

#                     # On confirme la transcription, puis on continue le flux comme si c’était du texte
#                     await whatsapp.send_message(recipient_id=sender_id, message=f"📝 Transcription: {transcript}")
#                     message_text = transcript

#                 except Exception as e:
#                     print(f"[MEDIA] Error handling voice note: {e}")
#                     await whatsapp.send_message(
#                         recipient_id=sender_id,
#                         message="❌ J’ai reçu un audio mais je n’ai pas pu le traiter. Réessaie, stp."
#                     )
#                     return
#             elif media.get("num_media", 0):
#                 # Média non audio: on log et on continue (pas de blocage)
#                 print(f"[MEDIA] Media received but not audio: content-type={ct}")
#     except Exception as e:
#         # En cas d'erreur média, on n'arrête pas le flux texte
#         print(f"[MEDIA] Unexpected media handling error: {e}")

#     # Normaliser message_text pour éviter None
#     message_text = (message_text or "").strip()

#     # ===================== 2) BRANCHES ÉTAT (suite de flux en cours) =====================
#     # 2-a) Suite d'un reschedule ? (sélection numérotée OU correction de titre)
#     if sender_id in conversation_state and (
#         conversation_state[sender_id].get("awaiting_reschedule_selection")
#         or conversation_state[sender_id].get("pending_reschedule_target")
#     ):
#         await handle_reschedule_followup(sender_id, message_text)
#         return

#     # 2-b) Réponse attendue pour confirmation d'annulation ?
#     if sender_id in conversation_state and conversation_state[sender_id].get("awaiting_cancel_confirmation"):
#         await handle_cancel_confirmation(sender_id, message_text)
#         return

#     # 2-c) Réponse de vérification générale ?
#     if sender_id in conversation_state and conversation_state[sender_id].get("awaiting_verification"):
#         print("DEBUG: Handling verification response")
#         await handle_verification_response(sender_id, message_text)
#         return

#     # 2-d) Réponse de résolution de conflit ?
#     if sender_id in conversation_state and conversation_state[sender_id].get("awaiting_conflict_resolution"):
#         print("DEBUG: Handling conflict resolution")
#         await handle_conflict_resolution(sender_id, message_text)
#         return

#     print("DEBUG: Processing as new message (not conflict resolution)")

#     # ===================== 3) QUICK PATH EMAIL (EN & FR) =====================
#     normalized_text = message_text.replace("“", '"').replace("”", '"').replace("’", "'")

#     pattern_en = re.compile(
#         r"""send\s+an\s+email\s+to\s*(?P<to>\S+)\s*
#             (?:\r?\n)+\s*subject\s*:\s*["']?(?P<subject>.+?)["']?\s*
#             (?:\r?\n)+\s*body\s*:\s*["']?(?P<body>[\s\S]+)""",
#         re.IGNORECASE | re.VERBOSE,
#     )
#     pattern_fr = re.compile(
#         r"""envoie\s+un\s+email\s+à\s*(?P<to>\S+)\s*
#             (?:\r?\n)+\s*objet\s*:\s*["']?(?P<subject>.+?)["']?\s*
#             (?:\r?\n)+\s*corps\s*:\s*["']?(?P<body>[\s\S]+)""",
#         re.IGNORECASE | re.VERBOSE,
#     )

#     m = pattern_en.search(normalized_text) or pattern_fr.search(normalized_text)
#     if m:
#         to = m.group("to").strip()
#         subject = m.group("subject").strip()
#         body = m.group("body").strip()

#         print(f"DEBUG: QUICK PATH EMAIL matched -> to={to}, subject={subject}, body_len={len(body)}")

#         quick_plan = ActionPlan(
#             summary=f"Send an email to {to} with subject '{subject}'",
#             actions=[Action(service="email", method="send_email", params={"to": to, "subject": subject, "body": body})],
#             requires_verification=True,
#         )

#         conversation_state[sender_id] = {"awaiting_verification": True, "pending_action": quick_plan}

#         preview = (
#             "I'll send this email:\n"
#             f"• To: {to}\n"
#             f"• Subject: {subject}\n"
#             f"• Body:\n{body}\n\n"
#             "Proceed? (yes/no)"
#         )
#         await whatsapp.send_message(recipient_id=sender_id, message=preview)
#         return

#     # ===================== 4) FAST PATH RESCHEDULE (avant LLM) =====================
#     try:
#         intent_probe = await message_parser.parse(message_text)
#         if intent_probe.get("intent") == "reschedule_event":
#             ents = intent_probe.get("entities", {})
#             new_start = ents.get("start_time_iso")
#             new_end = ents.get("end_time_iso")
#             if new_start and new_end:
#                 conversation_state.setdefault(sender_id, {})
#                 conversation_state[sender_id]["pending_reschedule_target"] = {
#                     "new_start": new_start,
#                     "new_end": new_end,
#                 }

#                 # Fenêtre = journée du new_start (on garde le suffixe TZ)
#                 tz_suffix = new_start[19:] if len(new_start) >= 24 else "Z"
#                 day = new_start[:10]
#                 day_start = f"{day}T00:00:00{tz_suffix}"
#                 day_end   = f"{day}T23:59:59{tz_suffix}"

#                 plan = ActionPlan(
#                     summary=f"Find event to reschedule on {day}",
#                     actions=[
#                         Action(
#                             service="calendar",
#                             method="list_events",
#                             params={"time_min": day_start, "time_max": day_end, "max_results": 10},
#                         )
#                     ],
#                     requires_verification=False,
#                 )

#                 # La suite du reschedule (choix / update) est gérée dans execute_action_plan
#                 response = await execute_action_plan(plan, sender_id)
#                 await whatsapp.send_message(recipient_id=sender_id, message=response)
#                 return
#     except Exception as e:
#         print(f"[FAST-RESCHEDULE] Parse or plan error ignored: {e}")

#     # ===================== 5) PIPELINE LLM =====================
#     try:
#         await whatsapp.send_message(recipient_id=sender_id, message="🤔 Thinking about your request...")

#         # Comprendre l'intention (parse complet)
#         intent = await message_parser.parse(message_text)
#         print(f"Parsed intent: {json.dumps(intent, indent=2)}")

#         # Raisonnement
#         reasoning_steps = await reasoner.reason(
#             prompt=message_text, intent=intent, context={"sender_id": sender_id}
#         )
#         print(f"Reasoning steps: {json.dumps(reasoning_steps, indent=2)}")

#         # Plan d'actions
#         action_plan = await action_planner.plan(intent=intent, reasoning=reasoning_steps)
#         print(f"Action plan: {action_plan.summary}")
#         print(f"Requires verification: {action_plan.requires_verification}")

#         # Exécution ou demande de validation
#         if action_plan.requires_verification:
#             conversation_state[sender_id] = {
#                 "awaiting_verification": True,
#                 "pending_action": action_plan,
#             }
#             verification_message = (
#                 "I'll help you with this. Here's what I'm planning to do:\n\n"
#                 f"{action_plan.summary}\n\n"
#                 "Would you like me to proceed? (yes/no)"
#             )
#             await whatsapp.send_message(recipient_id=sender_id, message=verification_message)
#         else:
#             response = await execute_action_plan(action_plan, sender_id)
#             await whatsapp.send_message(recipient_id=sender_id, message=response)

#     except Exception as e:
#         print(f"Error processing message: {str(e)}")
#         await whatsapp.send_message(
#             recipient_id=sender_id,
#             message=(
#                 f"I encountered an error while processing your request: {str(e)}\n\n"
#                 "Please try again with a different request."
#             ),
#         )



async def process_message(sender_id: str, message_text: str, media: Dict[str, Any] | None = None):
    """Boucle principale de traitement d'un message WhatsApp"""
    print(f"\n=== DEBUG: Processing '{message_text}' from {sender_id} ===")
    print(f"Conversation state: {conversation_state.get(sender_id, 'NONE')}")
    print("=" * 60)

    # == Réception d'un vocal WhatsApp ==
    try:
        if media and media.get("num_media", 0):
            ct = (media.get("content_type") or "").lower()
            url = media.get("url")
            if ct.startswith("audio/") and url:
                try:
                    local_path = download_twilio_media(url)
                    conversation_state.setdefault(sender_id, {})
                    conversation_state[sender_id]["last_voice_path"] = local_path
                    await whatsapp.send_message(
                        recipient_id=sender_id,
                        message="🎤 J’ai bien reçu ton message vocal. Je prépare la transcription…"
                    )
                    return
                except Exception as e:
                    print(f"[MEDIA] Error downloading voice note: {e}")
                    await whatsapp.send_message(
                        recipient_id=sender_id,
                        message="❌ J’ai reçu un audio mais je n’ai pas pu le télécharger. Réessaie, stp."
                    )
                    return
            else:
                print(f"[MEDIA] Media received but not audio: content-type={ct}")
    except Exception as e:
        print(f"[MEDIA] Unexpected media handling error: {e}")

    # 0-a) Suite d'un reschedule ? (sélection numérotée OU correction de titre)
    if sender_id in conversation_state and (
        conversation_state[sender_id].get("awaiting_reschedule_selection")
        or conversation_state[sender_id].get("pending_reschedule_target")
    ):
        await handle_reschedule_followup(sender_id, message_text)
        return

    # 0-b) Réponse attendue pour confirmation d'annulation ?
    if sender_id in conversation_state and conversation_state[sender_id].get("awaiting_cancel_confirmation"):
        await handle_cancel_confirmation(sender_id, message_text)
        return

    # 0-c) Réponse de vérification générale ?
    if sender_id in conversation_state and conversation_state[sender_id].get("awaiting_verification"):
        print("DEBUG: Handling verification response")
        await handle_verification_response(sender_id, message_text)
        return

    # 0-d) Réponse de résolution de conflit ?
    if sender_id in conversation_state and conversation_state[sender_id].get("awaiting_conflict_resolution"):
        print("DEBUG: Handling conflict resolution")
        await handle_conflict_resolution(sender_id, message_text)
        return

    print("DEBUG: Processing as new message (not conflict resolution)")

    # ---------------- QUICK PATH EMAIL (EN & FR) ----------------
    normalized_text = (
        (message_text or "").replace("“", '"').replace("”", '"').replace("’", "'")
    )
    pattern_en = re.compile(
        r"""send\s+an\s+email\s+to\s*(?P<to>\S+)\s*
            (?:\r?\n)+\s*subject\s*:\s*["']?(?P<subject>.+?)["']?\s*
            (?:\r?\n)+\s*body\s*:\s*["']?(?P<body>[\s\S]+)""",
        re.IGNORECASE | re.VERBOSE,
    )
    pattern_fr = re.compile(
        r"""envoie\s+un\s+email\s+à\s*(?P<to>\S+)\s*
            (?:\r?\n)+\s*objet\s*:\s*["']?(?P<subject>.+?)["']?\s*
            (?:\r?\n)+\s*corps\s*:\s*["']?(?P<body>[\s\S]+)""",
        re.IGNORECASE | re.VERBOSE,
    )
    m = pattern_en.search(normalized_text) or pattern_fr.search(normalized_text)
    if m:
        to = m.group("to").strip()
        subject = m.group("subject").strip()
        body = m.group("body").strip()

        print(f"DEBUG: QUICK PATH EMAIL matched -> to={to}, subject={subject}, body_len={len(body)}")

        quick_plan = ActionPlan(
            summary=f"Send an email to {to} with subject '{subject}'",
            actions=[Action(service="email", method="send_email", params={"to": to, "subject": subject, "body": body})],
            requires_verification=True,
        )
        conversation_state[sender_id] = {"awaiting_verification": True, "pending_action": quick_plan}

        preview = (
            "I'll send this email:\n"
            f"• To: {to}\n"
            f"• Subject: {subject}\n"
            f"• Body:\n{body}\n\n"
            "Proceed? (yes/no)"
        )
        await whatsapp.send_message(recipient_id=sender_id, message=preview)
        return
    # -------------- FIN QUICK PATH EMAIL -----------------------

    # ---------- FAST PATH RESCHEDULE (avant le try/LLM) ----------
    try:
        intent_probe = await message_parser.parse(message_text)
        if intent_probe.get("intent") == "reschedule_event":
            ents = intent_probe.get("entities", {})
            new_start = ents.get("start_time_iso")
            new_end = ents.get("end_time_iso")
            if new_start and new_end:
                conversation_state.setdefault(sender_id, {})
                conversation_state[sender_id]["pending_reschedule_target"] = {
                    "new_start": new_start,
                    "new_end": new_end,
                }
                tz_suffix = new_start[19:] if len(new_start) >= 24 else "Z"
                day = new_start[:10]
                day_start = f"{day}T00:00:00{tz_suffix}"
                day_end   = f"{day}T23:59:59{tz_suffix}"

                plan = ActionPlan(
                    summary=f"Find event to reschedule on {day}",
                    actions=[
                        Action(
                            service="calendar",
                            method="list_events",
                            params={"time_min": day_start, "time_max": day_end, "max_results": 10},
                        )
                    ],
                    requires_verification=False,
                )
                response = await execute_action_plan(plan, sender_id)
                await whatsapp.send_message(recipient_id=sender_id, message=response)
                return
    except Exception as e:
        print(f"[FAST-RESCHEDULE] Parse or plan error ignored: {e}")
    # ---------- FIN FAST PATH RESCHEDULE ------------------------

    try:
        # 1) Comprendre l'intention (parse complet)
        intent = await message_parser.parse(message_text)
        print(f"Parsed intent: {json.dumps(intent, indent=2)}")

        # 🆕 Répondre directement sur WhatsApp pour les questions générales
        if intent.get("intent") == "general_query":
            try:
                # Prompt court, neutre et FR par défaut (à adapter selon tes besoins)
                sys_msg = "Tu es un assistant clair et concis qui répond sur WhatsApp. Réponds en français si la question est en français."
                answer = await llm_service.generate(
                    prompt=message_text,
                    system_message=sys_msg,
                    max_tokens=600,
                )
                await whatsapp.send_message(recipient_id=sender_id, message=answer.strip())
                return
            except Exception as e:
                print(f"[GENERAL_QUERY] LLM error: {e}")
                # Fallback minimal
                await whatsapp.send_message(
                    recipient_id=sender_id,
                    message="Désolé, je n’ai pas pu formuler la réponse. Peux-tu reformuler ta question ?"
                )
                return

        await whatsapp.send_message(recipient_id=sender_id, message="🤔 Thinking about your request...")

        # 2) Raisonnement
        reasoning_steps = await reasoner.reason(
            prompt=message_text, intent=intent, context={"sender_id": sender_id}
        )
        print(f"Reasoning steps: {json.dumps(reasoning_steps, indent=2)}")

        # 3) Plan d'actions
        action_plan = await action_planner.plan(intent=intent, reasoning=reasoning_steps)
        print(f"Action plan: {action_plan.summary}")
        print(f"Requires verification: {action_plan.requires_verification}")

        # 4) Exécution ou demande de validation
        if action_plan.requires_verification:
            conversation_state[sender_id] = {
                "awaiting_verification": True,
                "pending_action": action_plan,
            }
            verification_message = (
                "I'll help you with this. Here's what I'm planning to do:\n\n"
                f"{action_plan.summary}\n\n"
                "Would you like me to proceed? (yes/no)"
            )
            await whatsapp.send_message(recipient_id=sender_id, message=verification_message)
        else:
            response = await execute_action_plan(action_plan, sender_id)
            await whatsapp.send_message(recipient_id=sender_id, message=response)

    except Exception as e:
        print(f"Error processing message: {str(e)}")
        await whatsapp.send_message(
            recipient_id=sender_id,
            message=(
                f"I encountered an error while processing your request: {str(e)}\n\n"
                "Please try again with a different request."
            ),
        )


async def handle_verification_response(sender_id: str, message_text: str):
    """Traite OUI/NON sur une action planifiée"""
    state = conversation_state[sender_id]

    if _is_yes(message_text):
        await whatsapp.send_message(recipient_id=sender_id, message="Processing your request now...")
        response = await execute_action_plan(state["pending_action"], sender_id)
        await whatsapp.send_message(recipient_id=sender_id, message=response)
        conversation_state[sender_id] = {}
        return

    if _is_no(message_text):
        await whatsapp.send_message(recipient_id=sender_id, message="Action cancelled. How else can I help you?")
        conversation_state[sender_id] = {}
        return

    await whatsapp.send_message(
        recipient_id=sender_id, message="I'm not sure if that's a yes or a no. Please respond with 'yes' or 'no'."
    )



async def handle_cancel_confirmation(sender_id: str, message_text: str):
    """Gère la réponse 'yes/no' lorsqu'on a proposé d'annuler un événement trouvé."""
    state = conversation_state.get(sender_id, {})
    pending = state.get("pending_cancel")
    if not pending:
        await whatsapp.send_message(
            recipient_id=sender_id,
            message="I lost the context of the event to cancel. Could you repeat which one?",
        )
        conversation_state[sender_id] = {}
        return

    if _is_yes(message_text):
        event_id = pending["event_id"]
        res = await calendar.execute("delete_event", {"event_id": event_id})
        if res.get("status") == "success":
            msg = (
                f"✅ Event *{pending.get('summary','(no title)')}* "
                f"({pending.get('start','')} → {pending.get('end','')}) has been cancelled."
            )
        else:
            msg = f"❌ Failed to cancel the event: {res.get('message', 'Unknown error')}"
        await whatsapp.send_message(recipient_id=sender_id, message=msg)
        conversation_state[sender_id] = {}
        return

    if _is_no(message_text):
        await whatsapp.send_message(recipient_id=sender_id, message="Okay, I won't cancel it.")
        conversation_state[sender_id] = {}
        return

    await whatsapp.send_message(
        recipient_id=sender_id, message="Please reply with *yes* or *no* to confirm the cancellation."
    )


async def handle_conflict_resolution(sender_id: str, message_text: str):
    """Résolution des conflits via LLM"""
    state = conversation_state.get(sender_id, {})
    conflicts = state.get("conflicts", [])
    alternative_times = state.get("alternative_times", [])
    original_action = state.get("original_action")

    if not original_action:
        await whatsapp.send_message(
            recipient_id=sender_id, message="Sorry, I lost track of what we were scheduling. Could you try again?"
        )
        conversation_state[sender_id] = {}
        return

    system_message = """
    You are resolving a calendar scheduling conflict. Analyze the user's response to determine their intent.

    Understand natural responses like:
    - "reschedule to 9am" or "move it to 9am tomorrow" 
    - "cancel" or "forget it"
    - "create anyway" or "ignore the conflict"
    - "use the first suggestion" or "option 1"
    """

    resolution_prompt = f"""
    The user wanted to schedule: {original_action.params.get('summary', 'an event')}

    Conflicts found: {len(conflicts)} existing events

    Alternative times offered:
    {[f"{i+1}. {TimeConverter.format_time_range(alt[0], alt[1])}" for i, alt in enumerate(alternative_times)]}

    User's response: "{message_text}"

    What does the user want to do?
    """

    output_schema = {
        "type": "object",
        "properties": {
            "intent": {
                "type": "string",
                "enum": [
                    "reschedule_to_suggested",
                    "reschedule_to_custom",
                    "override_conflicts",
                    "cancel",
                    "unclear",
                ],
            },
            "suggested_time_index": {"type": "integer"},
            "custom_time": {"type": "string"},
        },
        "required": ["intent"],
    }

    try:
        analysis = await llm_service.structured_generate(
            prompt=resolution_prompt, output_schema=output_schema, system_message=system_message
        )

        print(f"Conflict resolution analysis: {analysis}")
        intent = analysis.get("intent")

        if intent == "cancel":
            await whatsapp.send_message(
                recipient_id=sender_id,
                message="✅ No problem! I've cancelled the event creation. Let me know if you need anything else.",
            )

        elif intent == "override_conflicts":
            await create_event_ignoring_conflicts(sender_id, original_action)

        elif intent == "reschedule_to_suggested":
            time_index = analysis.get("suggested_time_index", 0)
            if 0 <= time_index < len(alternative_times):
                start_time, end_time = alternative_times[time_index]
                await reschedule_to_time(sender_id, original_action, start_time, end_time)
            else:
                await whatsapp.send_message(
                    recipient_id=sender_id, message="I'm not sure which time you meant. Could you be more specific?"
                )
                return

        elif intent == "reschedule_to_custom":
            custom_time = analysis.get("custom_time", message_text)
            await handle_custom_reschedule(sender_id, original_action, custom_time)
            return

        else:
            await whatsapp.send_message(
                recipient_id=sender_id,
                message=(
                    "I'm not sure what you'd like to do. You can:\n"
                    "• Say 'reschedule to 9am' for a specific time\n"
                    "• Say 'cancel' to cancel\n"
                    "• Say 'create anyway' to ignore conflicts"
                ),
            )
            return

    except Exception as e:
        print(f"Error in conflict resolution: {str(e)}")
        await whatsapp.send_message(
            recipient_id=sender_id, message="I had trouble understanding your response. Could you try again?"
        )
        return

    conversation_state[sender_id] = {}


async def create_event_ignoring_conflicts(sender_id: str, original_action):
    """Création forcée malgré conflit"""
    try:
        original_action.params["check_for_conflicts"] = False
        service = action_planner.available_services.get(original_action.service)
        result = await service.execute(method=original_action.method, params=original_action.params)

        if result.get("status") == "success":
            await whatsapp.send_message(
                recipient_id=sender_id,
                message=(
                    f"✅ Created your event '{original_action.params.get('summary', 'Event')}' "
                    f"despite the conflicts. You now have overlapping events."
                ),
            )
        else:
            await whatsapp.send_message(
                recipient_id=sender_id,
                message=f"❌ Sorry, I couldn't create the event: {result.get('message', 'Unknown error')}",
            )
    except Exception as e:
        await whatsapp.send_message(recipient_id=sender_id, message=f"❌ Error creating event: {str(e)}")


async def handle_custom_reschedule(sender_id: str, original_action, custom_time_text: str):
    """Reschedule sur base d'un texte libre"""
    try:
        parse_message = f"Schedule {original_action.params.get('summary', 'meeting')} {custom_time_text}"
        intent = await message_parser.parse(parse_message)
        entities = intent.get("entities", {})

        if "start_time_iso" in entities and "end_time_iso" in entities:
            start_time = entities["start_time_iso"]
            end_time = entities["end_time_iso"]

            calendar_service = action_planner.available_services.get("calendar")
            conflict_check = await calendar_service.check_conflicts(start_time, end_time)

            if conflict_check.get("has_conflicts"):
                conflicts = conflict_check.get("conflicts", [])
                await whatsapp.send_message(
                    recipient_id=sender_id,
                    message=(
                        f"The time you suggested ({TimeConverter.format_time_range(start_time, end_time)}) "
                        f"also has conflicts with {len(conflicts)} existing events. "
                        f"Would you like to try a different time or create it anyway?"
                    ),
                )
                conversation_state[sender_id] = {
                    "awaiting_conflict_resolution": True,
                    "conflicts": conflicts,
                    "original_action": original_action,
                    "alternative_times": [(start_time, end_time)],
                }
            else:
                await reschedule_to_time(sender_id, original_action, start_time, end_time)
        else:
            await whatsapp.send_message(
                recipient_id=sender_id,
                message=(
                    "I couldn't understand the time you suggested. Could you try saying it differently? "
                    "For example: 'reschedule to tomorrow at 2pm' or 'move it to next Monday morning'"
                ),
            )

    except Exception as e:
        print(f"Error parsing custom reschedule time: {str(e)}")
        await whatsapp.send_message(
            recipient_id=sender_id,
            message=(
                "I had trouble understanding the time you suggested. "
                "Could you try being more specific? For example: 'reschedule to tomorrow at 2pm'"
            ),
        )


async def reschedule_to_time(sender_id: str, original_action, start_time: str, end_time: str):
    """Reschedule avec heures connues"""
    try:
        original_action.params["start_time"] = start_time
        original_action.params["end_time"] = end_time
        original_action.params["check_for_conflicts"] = False

        service = action_planner.available_services.get(original_action.service)
        result = await service.execute(method=original_action.method, params=original_action.params)

        if result.get("status") == "success":
            time_range = TimeConverter.format_time_range(start_time, end_time)
            response = (
                "✅ Perfect! I've scheduled your event:\n\n"
                f"*{original_action.params.get('summary', 'Event')}*\n"
                f"📅 {datetime.fromisoformat(start_time.replace('Z', '+00:00')).strftime('%A, %B %d, %Y')}\n"
                f"🕐 {time_range}\n"
            )
            if original_action.params.get("location"):
                response += f"📍 {original_action.params['location']}\n"
            response += "\nAnything else I can help you with?"
        else:
            response = f"❌ Sorry, I couldn't schedule the event: {result.get('message', 'Unknown error')}"
    except Exception as e:
        response = f"❌ Error scheduling event: {str(e)}"

    await whatsapp.send_message(recipient_id=sender_id, message=response)





async def execute_action_plan(action_plan, sender_id: str) -> str:
    """Exécution des actions + gestion des conflits + hotfix delete + confirmation cancel + reschedule
       ⚠️ Les messages interactifs (confirmations/listes) sont envoyés directement via WhatsApp pour
       éviter toute perte en cas de reload et pour améliorer la réactivité.
    """
    results = []
    # Contexte pour relier list_events -> delete_event
    calendar_ctx = {"time_min": None, "time_max": None, "events": []}

    # Flux d'annulation ?
    is_cancel_flow = any(
        a.service == "calendar" and a.method in {"delete_event", "list_events"}
        for a in action_plan.actions
    )

    for action in action_plan.actions:
        service_name = action.service
        service = action_planner.available_services.get(service_name)

        if not service:
            results.append({"error": f"Service {service_name} not available"})
            continue

        try:
            # Normalisation des heures pour create_event
            if service_name == "calendar" and action.method == "create_event":
                if "start_time" in action.params and "end_time" in action.params:
                    s = action.params["start_time"]
                    e = action.params["end_time"]
                    s, e = service._ensure_iso_format(s, e)
                    action.params["start_time"] = s
                    action.params["end_time"] = e

            # 🔧 HOTFIX delete_event : résoudre event_id si absent
            if service_name == "calendar" and action.method == "delete_event":
                event_id = action.params.get("event_id")
                if not event_id or event_id == "PLACEHOLDER_EVENT_ID":
                    start_iso = action.params.get("start_time") or action.params.get("start_time_iso")
                    end_iso = action.params.get("end_time") or action.params.get("end_time_iso")
                    if not (start_iso and end_iso):
                        start_iso = calendar_ctx["time_min"]
                        end_iso = calendar_ctx["time_max"]
                    if not (start_iso and end_iso):
                        # Envoi direct
                        await whatsapp.send_message(
                            recipient_id=sender_id,
                            message="Il me manque l’identifiant de l’événement ou le créneau horaire pour le supprimer."
                        )
                        return " "

                    start_iso, end_iso = calendar._ensure_iso_format(start_iso, end_iso)

                    events = calendar_ctx["events"]
                    if not events:
                        list_res = await calendar.execute(
                            "list_events", {"time_min": start_iso, "time_max": end_iso, "max_results": 5}
                        )
                        if list_res.get("status") == "success":
                            events = list_res.get("events", [])

                    if events:
                        wanted_summary = (action.params.get("summary") or "").lower().strip()
                        chosen = None
                        if wanted_summary:
                            for ev in events:
                                if ev.get("summary", "").lower().strip() == wanted_summary:
                                    chosen = ev
                                    break
                        if not chosen:
                            chosen = events[0]
                        action.params["event_id"] = chosen["id"]
                        print(f"[HOTFIX] Resolved event_id for delete_event -> {chosen['id']}")
                    else:
                        await whatsapp.send_message(
                            recipient_id=sender_id,
                            message=f"Je n’ai trouvé aucun événement entre {start_iso} et {end_iso} à supprimer."
                        )
                        return " "

            print(f"Executing {service_name}.{action.method} with params: {json.dumps(action.params, indent=2)}")
            result = await service.execute(method=action.method, params=action.params)
            print(f"Action result: {json.dumps(result, indent=2)}")

            # Mémoriser le contexte list_events
            if service_name == "calendar" and action.method == "list_events" and result.get("status") == "success":
                calendar_ctx["time_min"] = action.params.get("time_min")
                calendar_ctx["time_max"] = action.params.get("time_max")
                calendar_ctx["events"] = result.get("events", [])

                # 🆕 Branche RESCHEDULE : si on a un nouveau créneau enregistré
                if conversation_state.get(sender_id, {}).get("pending_reschedule_target"):
                    evs = result.get("events", [])
                    target = conversation_state[sender_id]["pending_reschedule_target"]
                    new_start = target.get("new_start")
                    new_end = target.get("new_end")

                    if not evs:
                        conversation_state[sender_id].pop("pending_reschedule_target", None)
                        await whatsapp.send_message(
                            recipient_id=sender_id,
                            message="I couldn't find any event in that time window to reschedule."
                        )
                        return " "

                    if len(evs) == 1:
                        ev = evs[0]
                        upd = await action_planner.available_services["calendar"].execute("update_event", {
                            "event_id": ev["id"],
                            "start_time": new_start,
                            "end_time": new_end,
                        })
                        conversation_state[sender_id].pop("pending_reschedule_target", None)
                        if upd.get("status") == "success":
                            await whatsapp.send_message(
                                recipient_id=sender_id,
                                message=(f"✅ Event *{ev.get('summary','(no title)')}* rescheduled to "
                                         f"{TimeConverter.format_time_range(new_start, new_end)}.")
                            )
                            return " "
                        else:
                            await whatsapp.send_message(
                                recipient_id=sender_id,
                                message=f"❌ Failed to reschedule: {upd.get('message','Unknown error')}"
                            )
                            return " "

                    # Plusieurs évènements → demander un choix
                    options = []
                    for i, e in enumerate(evs, 1):
                        options.append(f"{i}. *{e.get('summary','(no title)')}* — {e.get('start','')} → {e.get('end','')}")
                    conversation_state[sender_id]["awaiting_reschedule_selection"] = True
                    conversation_state[sender_id]["reschedule_candidates"] = evs

                    await whatsapp.send_message(
                        recipient_id=sender_id,
                        message=("I found multiple events. Which one should I reschedule to "
                                 f"{TimeConverter.format_time_range(new_start, new_end)}?\n\n"
                                 + "\n".join(options) + "\n\nReply with the number (e.g., 1).")
                    )
                    return " "

                # ✅ Confirmation d'annulation : si on est dans un flux cancel
                if is_cancel_flow:
                    evs = result.get("events", [])
                    if len(evs) == 1:
                        ev = evs[0]
                        conversation_state[sender_id] = {
                            "awaiting_cancel_confirmation": True,
                            "pending_cancel": {
                                "event_id": ev["id"],
                                "summary": ev.get("summary", ""),
                                "start": ev.get("start", ""),
                                "end": ev.get("end", ""),
                            },
                        }
                        human_start = ev.get("start", "")
                        human_end = ev.get("end", "")

                        # 🔊 Envoi direct
                        await whatsapp.send_message(
                            recipient_id=sender_id,
                            message=(
                                "Okay! I checked for an event in that time window and I found one:\n\n"
                                f"*{ev.get('summary','(no title)')}* — {human_start} → {human_end}\n\n"
                                "Do you want me to cancel it? (*yes/no*)"
                            )
                        )
                        return " "

                    if len(evs) > 1:
                        bullet = "\n".join(
                            f"- {e.get('summary','(no title)')} ({e.get('start','')} → {e.get('end','')})"
                            for e in evs[:5]
                        )
                        await whatsapp.send_message(
                            recipient_id=sender_id,
                            message=("I found multiple events at/around that time. "
                                     "Which one should I cancel?\n" + bullet +
                                     "\n\nReply with the exact title or time window.")
                        )
                        return " "

                    await whatsapp.send_message(
                        recipient_id=sender_id,
                        message="I couldn't find any event in that time window to cancel."
                    )
                    return " "

            # Gestion de conflits (create_event)
            if service_name == "calendar" and action.method == "create_event" and result.get("status") == "conflict":
                conflicts = result.get("conflicts", [])
                start_time = action.params["start_time"]
                end_time = action.params["end_time"]

                calendar_service = action_planner.available_services.get("calendar")
                alternative_times = await TimeConverter.get_smart_alternative_times(
                    start_time, end_time, conflicts, calendar_service
                )

                conversation_state[sender_id] = {
                    "awaiting_conflict_resolution": True,
                    "conflicts": conflicts,
                    "alternative_times": alternative_times,
                    "original_action": action,
                }

                conflict_message = f"I found a scheduling conflict with your '{action.params.get('summary', 'Event')}'.\n\n"
                conflict_message += "**Existing events at that time:**\n"
                for i, conflict in enumerate(conflicts, 1):
                    conflict_summary = conflict.get("summary", "Untitled")
                    conflict_start = conflict.get("start", "Unknown time")
                    conflict_message += f"{i}. {conflict_summary} at {conflict_start}\n"

                if alternative_times:
                    conflict_message += "\n**Here are some available alternative times:**\n"
                    for i, (alt_start, alt_end) in enumerate(alternative_times[:3], 1):
                        time_range = TimeConverter.format_time_range(alt_start, alt_end)
                        conflict_message += f"{i}. {time_range}\n"

                conflict_message += (
                    "\n**What would you like to do?**\n"
                    "• Say 'reschedule to 9am' (or any specific time)\n"
                    "• Say 'cancel' to cancel the event\n"
                    "• Say 'create anyway' to ignore conflicts"
                )

                # 🔊 Envoi direct du message de conflit
                await whatsapp.send_message(recipient_id=sender_id, message=conflict_message)
                return " "

            results.append(result)

        except Exception as e:
            error_msg = f"Error with {service_name}: {str(e)}"
            print(error_msg)
            results.append({"error": error_msg})

    # Réponse globale pour les cas non interceptés (non interactifs)
    response = await action_planner.generate_response(action_plan=action_plan, results=results)
    return response


async def handle_reschedule_followup(sender_id: str, message_text: str):
    """
    Prend la suite d'un reschedule :
    - si l'utilisateur tape un numéro (1, 2, …) on choisit ce candidat
    - sinon on tente de faire correspondre par titre (ex: "dentiste")
    Puis on appelle update_event avec le nouvel horaire mémorisé.
    """
    state = conversation_state.get(sender_id, {})
    target = state.get("pending_reschedule_target")
    candidates = state.get("reschedule_candidates", [])

    if not target:
        await whatsapp.send_message(recipient_id=sender_id, message="I lost the reschedule context—could you rephrase the request?")
        conversation_state[sender_id] = {}
        return

    # 1) Essayer "numéro de liste"
    text = message_text.strip().lower()
    chosen = None
    if text.isdigit():
        idx = int(text) - 1
        if 0 <= idx < len(candidates):
            chosen = candidates[idx]

    # 2) Sinon, matcher par titre (ex: "dentiste")
    if not chosen and candidates:
        wanted = text
        for ev in candidates:
            if ev.get("summary", "").strip().lower() == wanted:
                chosen = ev
                break

    if not chosen:
        # Si on n'a pas encore de candidats (ex. l'utilisateur a juste dit "c'est dentiste")
        # relancer un list_events rapide sur la journée du new_start et re-matcher
        new_start = target["new_start"]
        day_start = new_start[:10] + "T00:00:00" + new_start[19:]
        day_end   = new_start[:10] + "T23:59:59" + new_start[19:]

        res = await action_planner.available_services["calendar"].execute(
            "list_events", {"time_min": day_start, "time_max": day_end, "max_results": 25}
        )
        if res.get("status") == "success":
            evs = res.get("events", [])
            for ev in evs:
                if ev.get("summary", "").strip().lower() == text:
                    chosen = ev
                    candidates = evs
                    break

    if not chosen:
        # Toujours pas trouvé → proposer les options
        if candidates:
            lines = [
                f"{i+1}. *{e.get('summary','(no title)')}* — {e.get('start','')} → {e.get('end','')}"
                for i, e in enumerate(candidates, 1)
            ]
            await whatsapp.send_message(
                recipient_id=sender_id,
                message="I couldn't match that title. Which one should I reschedule?\n\n" + "\n".join(lines) + "\n\nReply with the number."
            )
            # On reste en attente de sélection
            conversation_state[sender_id]["awaiting_reschedule_selection"] = True
            conversation_state[sender_id]["reschedule_candidates"] = candidates
            return
        else:
            await whatsapp.send_message(
                recipient_id=sender_id,
                message="I couldn’t find any event for that day. Try: “list my events on 22 Oct” first."
            )
            conversation_state[sender_id] = {}
            return

    # On a un évènement choisi → UPDATE
    upd = await action_planner.available_services["calendar"].execute("update_event", {
        "event_id": chosen["id"],
        "start_time": target["new_start"],
        "end_time": target["new_end"],
    })
    # Nettoyage d'état
    conversation_state[sender_id].pop("pending_reschedule_target", None)
    conversation_state[sender_id].pop("awaiting_reschedule_selection", None)
    conversation_state[sender_id].pop("reschedule_candidates", None)

    if upd.get("status") == "success":
        await whatsapp.send_message(
            recipient_id=sender_id,
            message=f"✅ *{chosen.get('summary','(no title)')}* moved to {TimeConverter.format_time_range(target['new_start'], target['new_end'])}."
        )
    else:
        await whatsapp.send_message(
            recipient_id=sender_id,
            message=f"❌ Failed to reschedule: {upd.get('message','Unknown error')}"
        )



if __name__ == "__main__":
    import uvicorn

    print("Starting full WhatsApp AI Agent with:")
    print(f"- LLM: {llm_service.model}")
    print(f"- Services: {', '.join(available_services.keys())}")
    print("- Intelligent conflict resolution enabled")
    print("- Smart alternative time suggestions")

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
