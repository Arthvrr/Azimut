import html
import logging
import os
import requests
from urllib.parse import quote
from typing import Optional
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, Field, field_validator
from supabase import Client, create_client
from dotenv import load_dotenv
from collections import defaultdict, deque
import time

_rate_buckets: dict[str, deque[float]] = defaultdict(deque)

def enforce_rate_limit(key: str, max_requests: int, window_seconds: int) -> None:
    now = time.monotonic()
    bucket = _rate_buckets[key]
    while bucket and (now - bucket[0]) > window_seconds:
        bucket.popleft()
    if len(bucket) >= max_requests:
        raise HTTPException(
            status_code=429,
            detail="Trop de requêtes effectuées. Veuillez patienter avant de réessayer.",
        )
    bucket.append(now)

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
BREVO_API_KEY = os.getenv("BREVO_API_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise ValueError("Les variables d'environnement SUPABASE_URL ou SUPABASE_KEY sont manquantes.")

MAX_ATTACHMENT_B64_LEN = 7_000_000  # ~5 Mo max en base64
BREVO_TIMEOUT = 15
BREVO_BATCH_TIMEOUT = 45  # un appel groupé transporte jusqu'à BREVO_BATCH_SIZE destinataires
BREVO_BATCH_SIZE = 100    # Brevo accepte 1000 versions par appel ; 100 garde des requêtes légères
BREVO_URL = "https://api.brevo.com/v3/smtp/email"
SENDER_EMAIL = "communication@azimut-app.be"
UNSUBSCRIBE_BASE_URL = "https://azimut-api.onrender.com/api/v1/unsubscribe"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("azimut")

app = FastAPI(title="Azimut API", version="1.1")
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

security = HTTPBearer()


def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)) -> str:
    token = credentials.credentials
    try:
        user_response = supabase.auth.get_user(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Accès refusé : Token invalide ou expiré.")

    if not user_response or not user_response.user or not user_response.user.email:
        raise HTTPException(status_code=401, detail="Accès refusé : Token invalide ou expiré.")

    return user_response.user.email


app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://azimut-app.be", "https://www.azimut-app.be"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.get("/")
def read_root():
    return {"status": "online", "message": "L'API Azimut est en ligne et fonctionne parfaitement !"}


def get_section_and_unit_names(section_id: int):
    res = supabase.table("sections").select("nom, unites(nom_complet)").eq("id", section_id).execute()
    if not res.data:
        return "Section", "Unité Scoute"
    return res.data[0]["nom"], res.data[0]["unites"]["nom_complet"]


def safe_html(value: str) -> str:
    """Échappe pour le HTML et neutralise la syntaxe de template Brevo ({{ }}, {% %})."""
    return html.escape(value or "").replace("{", "&#123;").replace("}", "&#125;")


def safe_subject(value: str) -> str:
    """Le sujet n'est pas du HTML : on casse seulement les balises de template Brevo."""
    return (value or "").replace("{{", "{ {").replace("}}", "} }").replace("{%", "{ %").replace("%}", "% }")


def unsubscribe_link(token: str) -> str:
    return f"{UNSUBSCRIBE_BASE_URL}?token={quote(str(token), safe='')}"


def send_brevo_batch(
    context: str,
    sender_name: str,
    subject: str,
    recipients: list[tuple[str, str]],
    attachment: Optional["Attachment"] = None,
) -> dict:
    """
    Envoie un e-mail personnalisé à chaque destinataire via messageVersions :
    un appel Brevo par lot de BREVO_BATCH_SIZE (et non plus un appel par destinataire).
    La pièce jointe n'est transmise qu'une fois par lot.
    recipients : liste de (email, html_personnalisé).
    Retourne {"sent": int, "failed": int, "total": int}. Chaque échec est loggé.
    """
    headers = {"accept": "application/json", "api-key": BREVO_API_KEY, "content-type": "application/json"}
    total = len(recipients)
    sent = 0
    failed = 0
    batches = [recipients[i : i + BREVO_BATCH_SIZE] for i in range(0, total, BREVO_BATCH_SIZE)]

    for index, batch in enumerate(batches, start=1):
        payload = {
            "sender": {"name": sender_name, "email": SENDER_EMAIL},
            "subject": safe_subject(subject),
            # Contenu par défaut exigé par Brevo ; chaque version le remplace par son HTML personnalisé
            "htmlContent": batch[0][1],
            "messageVersions": [{"to": [{"email": email}], "htmlContent": body} for email, body in batch],
        }
        if attachment:
            payload["attachment"] = [{"name": attachment.name, "content": attachment.content}]

        started = time.monotonic()
        try:
            res = requests.post(BREVO_URL, json=payload, headers=headers, timeout=BREVO_BATCH_TIMEOUT)
        except requests.RequestException as exc:
            failed += len(batch)
            logger.error(
                "[BREVO %s] lot %d/%d : échec réseau (%s) après %.1fs, %d destinataire(s) non envoyé(s)",
                context, index, len(batches), type(exc).__name__, time.monotonic() - started, len(batch),
            )
            continue

        elapsed = time.monotonic() - started
        if res.status_code == 201:
            sent += len(batch)
            logger.info("[BREVO %s] lot %d/%d : %d e-mail(s) acceptés en %.1fs", context, index, len(batches), len(batch), elapsed)
        else:
            failed += len(batch)
            logger.error(
                "[BREVO %s] lot %d/%d : HTTP %s en %.1fs, %d destinataire(s) non envoyé(s). Réponse : %s",
                context, index, len(batches), res.status_code, elapsed, len(batch), res.text[:500],
            )

    logger.info("[BREVO %s] bilan : %d/%d envoyés, %d échec(s)", context, sent, total, failed)
    return {"sent": sent, "failed": failed, "total": total}


def batch_result_response(result: dict, label: str) -> dict:
    """Transforme le bilan d'envoi en réponse API (502 si rien n'est parti)."""
    if result["sent"] == 0:
        raise HTTPException(
            status_code=502,
            detail=f"Aucun e-mail n'a pu être envoyé ({result['total']} destinataire(s)). Réessayez plus tard ou contactez l'administrateur.",
        )
    if result["failed"]:
        message = f"{result['sent']}/{result['total']} e-mails envoyés à {label}. {result['failed']} n'ont pas pu partir, réessayez plus tard."
        status = "partial"
    else:
        message = f"{result['sent']}/{result['total']} e-mails envoyés avec succès à {label} !"
        status = "success"
    return {"status": status, "message": message, **result}


class Attachment(BaseModel):
    name: str
    content: str

    @field_validator("content")
    @classmethod
    def check_size(cls, v: str) -> str:
        if len(v) > MAX_ATTACHMENT_B64_LEN:
            raise ValueError("Pièce jointe trop volumineuse (max 5 Mo).")
        return v


class MassEmailRequest(BaseModel):
    subject: str = Field(..., min_length=1, max_length=200)
    message: str = Field(..., min_length=1, max_length=10_000)
    section_id: int
    attachment: Optional[Attachment] = None


class DirectEmailRequest(BaseModel):
    parent_email: EmailStr
    subject: str = Field(..., min_length=1, max_length=200)
    message: str = Field(..., min_length=1, max_length=10_000)
    chef_email: EmailStr
    attachment: Optional[Attachment] = None


class UnitEmailRequest(BaseModel):
    subject: str = Field(..., min_length=1, max_length=200)
    message: str = Field(..., min_length=1, max_length=10_000)
    unite_id: int
    attachment: Optional[Attachment] = None


class SuperAdminSectionEmailRequest(BaseModel):
    subject: str = Field(..., min_length=1, max_length=200)
    message: str = Field(..., min_length=1, max_length=10_000)
    section_id: int
    unite_id: int


class ParentToChefEmailRequest(BaseModel):
    chef_email: EmailStr
    subject: str = Field(..., min_length=1, max_length=200)
    message: str = Field(..., min_length=1, max_length=10_000)
    parent_email: EmailStr


class ResetYearRequest(BaseModel):
    unite_id: int


@app.get("/api/v1/unsubscribe", response_class=HTMLResponse)
def unsubscribe(request: Request, token: str = Query(...)):
    try:
        client_ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")).split(",")[0].strip()
        enforce_rate_limit(f"unsub:{client_ip}", max_requests=10, window_seconds=60)
        response = (
            supabase.table("newsletter_subscribers")
            .update({"is_subscribed": False})
            .eq("unsubscribe_token", token)
            .execute()
        )

        if not response.data:
            return """
            <html>
                <head><meta charset="UTF-8"><script src="https://cdn.tailwindcss.com"></script></head>
                <body class="bg-gray-50 flex items-center justify-center min-h-screen">
                    <div class="bg-white p-8 rounded-2xl shadow-sm border border-red-100 text-center max-w-sm">
                        <h1 class="text-2xl font-bold text-red-600 mb-2">Erreur</h1>
                        <p class="text-gray-600">Le lien de désinscription est invalide ou a déjà été utilisé.</p>
                        <a href="https://azimut-app.be" class="mt-6 block text-blue-600 font-bold hover:underline">Retour à l'accueil</a>
                    </div>
                </body>
            </html>
            """

        return """
        <html>
            <head><meta charset="UTF-8"><script src="https://cdn.tailwindcss.com"></script></head>
            <body class="bg-gray-50 flex items-center justify-center min-h-screen">
                <div class="bg-white p-8 rounded-2xl shadow-sm border border-green-100 text-center max-w-sm">
                    <div class="w-16 h-16 bg-green-100 text-green-600 rounded-full flex items-center justify-center mx-auto mb-4">
                        <svg class="w-8 h-8" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7"></path></svg>
                    </div>
                    <h1 class="text-2xl font-bold text-gray-900 mb-2">Désinscription réussie</h1>
                    <p class="text-gray-600 mb-6">Vous ne recevrez plus de newsletters pour cette section.</p>
                    <a href="https://azimut-app.be" class="block bg-gray-900 text-white py-3 rounded-lg font-bold hover:bg-black transition-colors">Retour à l'accueil</a>
                </div>
            </body>
        </html>
        """
    except HTTPException:
        raise
    except Exception as e:
        print(f"[API ERROR /unsubscribe] {e}")
        raise HTTPException(status_code=500, detail="Une erreur interne est survenue.")


@app.post("/api/v1/send-mass-newsletter")
def send_mass_newsletter(payload: MassEmailRequest, current_email: str = Depends(get_current_user)):
    try:
        enforce_rate_limit(f"mass:{current_email}", max_requests=3, window_seconds=3600)
        chef_check = (
            supabase.table("admins")
            .select("id")
            .eq("email", current_email)
            .eq("section_id", payload.section_id)
            .execute()
        )
        if not chef_check.data:
            raise HTTPException(status_code=403, detail="Accès refusé : vous n'êtes pas chef de cette section.")

        sec_nom, unite_nom = get_section_and_unit_names(payload.section_id)
        safe_sec_nom = safe_html(sec_nom)
        safe_unite_nom = safe_html(unite_nom)
        safe_message = safe_html(payload.message)

        subscribers = (
            supabase.table("newsletter_subscribers")
            .select("email, unsubscribe_token")
            .eq("section_id", payload.section_id)
            .eq("is_subscribed", True)
            .execute()
            .data
        )
        if not subscribers:
            raise HTTPException(status_code=404, detail="Aucun abonné actif trouvé.")

        # Déduplication (insensible à la casse) : une adresse = un seul e-mail
        unique_subscribers: dict[str, str] = {}
        for sub in subscribers:
            email = (sub.get("email") or "").strip().lower()
            if email and email not in unique_subscribers:
                unique_subscribers[email] = sub["unsubscribe_token"]

        recipients = []
        for email, token in unique_subscribers.items():
            link = unsubscribe_link(token)
            html_content = f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e0e0e0; border-radius: 10px;">
                <h3 style="color: #2E7D32; margin-top: 0;">Newsletter {safe_sec_nom}</h3>
                <div style="white-space: pre-wrap; font-size: 15px; color: #333; line-height: 1.5;">{safe_message}</div>
                <br><br>
                <hr style="border: none; border-top: 1px solid #eaeaea; margin-top: 20px; margin-bottom: 20px;">
                <p style="font-size: 11px; color: gray; text-align: center; margin: 0;">
                    Cet e-mail vous a été envoyé par le Staff de la <strong>{safe_sec_nom}</strong> ({safe_unite_nom}).<br>
                    Pour vous désabonner, <a href="{link}" style="color: #2E7D32;">cliquez ici</a>.
                </p>
            </div>
            """
            recipients.append((email, html_content))

        result = send_brevo_batch(
            f"mass section={payload.section_id}", f"Staff {sec_nom}", payload.subject, recipients, payload.attachment
        )
        return batch_result_response(result, "la section")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("[API ERROR /send-mass-newsletter] %s", e)
        raise HTTPException(status_code=500, detail="Une erreur interne est survenue.")


@app.post("/api/v1/send-direct-email")
def send_direct_email(payload: DirectEmailRequest, current_email: str = Depends(get_current_user)):
    try:
        enforce_rate_limit(f"direct:{current_email}", max_requests=20, window_seconds=3600)
        if current_email.lower() != str(payload.chef_email).lower():
            raise HTTPException(status_code=403, detail="Usurpation d'identité bloquée.")

        admin_res = (
            supabase.table("admins")
            .select("section_id, first_name, totem")
            .eq("email", current_email)
            .execute()
        )
        if not admin_res.data:
            raise HTTPException(status_code=403, detail="Chef introuvable.")

        admin_info = admin_res.data[0]
        sec_id = admin_info["section_id"]
        target_email = str(payload.parent_email)

        # Contrôle du destinataire : parent, co-parent ou abonné de la section du chef uniquement
        is_primary_parent = (
            supabase.table("children")
            .select("id")
            .eq("section_id", sec_id)
            .eq("parent_email", target_email)
            .execute()
            .data
        )
        is_co_parent = (
            supabase.table("children")
            .select("id")
            .eq("section_id", sec_id)
            .eq("co_parent_email", target_email)
            .execute()
            .data
        )
        is_subscriber = (
            supabase.table("newsletter_subscribers")
            .select("id")
            .eq("section_id", sec_id)
            .eq("email", target_email)
            .execute()
            .data
        )

        if not is_primary_parent and not is_co_parent and not is_subscriber:
            raise HTTPException(status_code=403, detail="Destinataire hors de votre section.")

        sec_nom, unite_nom = get_section_and_unit_names(sec_id)
        totem_str = f' "{admin_info["totem"]}"' if admin_info.get("totem") else ""
        chef_name = f"{admin_info['first_name']}{totem_str}"

        safe_chef_name = safe_html(chef_name)
        safe_sec_nom = safe_html(sec_nom)
        safe_unite_nom = safe_html(unite_nom)
        safe_message = safe_html(payload.message)

        url = "https://api.brevo.com/v3/smtp/email"
        headers = {"accept": "application/json", "api-key": BREVO_API_KEY, "content-type": "application/json"}

        html_content = f"""
        <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e0e0e0; border-radius: 10px;">
            <h3 style="color: #2E7D32; margin-top: 0;">Message de {safe_chef_name} (Staff {safe_sec_nom})</h3>
            <div style="white-space: pre-wrap; font-size: 15px; color: #333; line-height: 1.5;">{safe_message}</div>
            <br><br>
            <hr style="border: none; border-top: 1px solid #eaeaea; margin-top: 20px; margin-bottom: 20px;">
            <p style="font-size: 11px; color: gray; text-align: center; margin: 0;">
                Cet e-mail personnel vous a été envoyé directement via le portail de l'<strong>{safe_unite_nom}</strong>.<br>
                Vous pouvez y répondre directement, le message sera transmis à <strong>{safe_chef_name}</strong>.
            </p>
        </div>
        """

        brevo_payload = {
            "sender": {"name": f"Staff {sec_nom}", "email": "communication@azimut-app.be"},
            "replyTo": {"email": current_email},
            "to": [{"email": target_email}],
            "subject": safe_subject(payload.subject),
            "htmlContent": html_content,
        }
        if payload.attachment:
            brevo_payload["attachment"] = [{"name": payload.attachment.name, "content": payload.attachment.content}]

        res = requests.post(url, json=brevo_payload, headers=headers, timeout=BREVO_TIMEOUT)
        if res.status_code == 201:
            return {"status": "success", "message": "E-mail envoyé avec succès au parent !"}

        print(f"[BREVO ERROR /send-direct-email] {res.status_code} {res.text}")
        raise HTTPException(status_code=502, detail="Impossible d'envoyer l'e-mail pour le moment.")

    except HTTPException:
        raise
    except Exception as e:
        print(f"[API ERROR /send-direct-email] {e}")
        raise HTTPException(status_code=500, detail="Une erreur interne est survenue.")


@app.post("/api/v1/send-parent-to-chef-email")
def send_parent_to_chef_email(payload: ParentToChefEmailRequest, current_email: str = Depends(get_current_user)):
    try:
        enforce_rate_limit(f"p2c:{current_email}", max_requests=5, window_seconds=3600)
        if current_email.lower() != str(payload.parent_email).lower():
            raise HTTPException(status_code=403, detail="Usurpation d'identité bloquée.")

        # 1. Sections auxquelles le parent est effectivement inscrit
        subs_res = (
            supabase.table("newsletter_subscribers")
            .select("section_id")
            .eq("email", current_email)
            .execute()
        )
        parent_section_ids = [s["section_id"] for s in (subs_res.data or [])]
        if not parent_section_ids:
            raise HTTPException(status_code=403, detail="Accès refusé : aucune section associée à votre compte.")

        # 2. Vérifier que le destinataire est bien un chef d'une de ces sections
        target_chef_email = str(payload.chef_email)
        chef_res = (
            supabase.table("admins")
            .select("email")
            .eq("email", target_chef_email)
            .in_("section_id", parent_section_ids)
            .execute()
        )
        if not chef_res.data:
            raise HTTPException(status_code=403, detail="Destinataire non autorisé.")

        safe_message = safe_html(payload.message)
        safe_parent_email = safe_html(current_email)

        url = "https://api.brevo.com/v3/smtp/email"
        headers = {"accept": "application/json", "api-key": BREVO_API_KEY, "content-type": "application/json"}

        html_content = f"""
        <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e0e0e0; border-radius: 10px;">
            <h3 style="color: #800020; margin-top: 0;">Message d'un Parent</h3>
            <div style="white-space: pre-wrap; font-size: 15px; color: #333; line-height: 1.5;">{safe_message}</div>
            <br><br>
            <hr style="border: none; border-top: 1px solid #eaeaea; margin-top: 20px; margin-bottom: 20px;">
            <p style="font-size: 11px; color: gray; text-align: center; margin: 0;">
                Envoyé par le parent : {safe_parent_email} via l'application Azimut.<br>
                Vous pouvez cliquer sur "Répondre" pour le contacter directement.
            </p>
        </div>
        """

        brevo_payload = {
            "sender": {"name": "Portail Parent", "email": "communication@azimut-app.be"},
            "replyTo": {"email": current_email},
            "to": [{"email": target_chef_email}],
            "subject": safe_subject(payload.subject),
            "htmlContent": html_content,
        }

        res = requests.post(url, json=brevo_payload, headers=headers, timeout=BREVO_TIMEOUT)
        if res.status_code == 201:
            return {"status": "success", "message": "Votre message a bien été transmis au chef !"}

        print(f"[BREVO ERROR /send-parent-to-chef-email] {res.status_code} {res.text}")
        raise HTTPException(status_code=502, detail="Impossible d'envoyer le message pour le moment.")

    except HTTPException:
        raise
    except Exception as e:
        print(f"[API ERROR /send-parent-to-chef-email] {e}")
        raise HTTPException(status_code=500, detail="Une erreur interne est survenue.")


@app.post("/api/v1/send-unit-newsletter")
def send_unit_newsletter(payload: UnitEmailRequest, current_email: str = Depends(get_current_user)):
    try:
        enforce_rate_limit(f"unit:{current_email}", max_requests=3, window_seconds=3600)
        admin_check = (
            supabase.table("superadmins")
            .select("id")
            .eq("email", current_email)
            .eq("unite_id", payload.unite_id)
            .execute()
        )
        if not admin_check.data:
            raise HTTPException(status_code=403, detail="Accès refusé : vous n'êtes pas Chef de cette Unité.")

        unit_res = supabase.table("unites").select("nom_complet").eq("id", payload.unite_id).execute()
        unite_nom = unit_res.data[0]["nom_complet"] if unit_res.data else "L'Unité Scoute"
        safe_unite_nom = safe_html(unite_nom)
        safe_message = safe_html(payload.message)

        sections_res = supabase.table("sections").select("id").eq("unite_id", payload.unite_id).execute()
        section_ids = [s["id"] for s in sections_res.data]
        if not section_ids:
            raise HTTPException(status_code=404, detail="Aucune section dans cette unité.")

        parents_res = (
            supabase.table("newsletter_subscribers")
            .select("email, unsubscribe_token")
            .in_("section_id", section_ids)
            .eq("is_subscribed", True)
            .execute()
        )
        chefs_res = supabase.table("admins").select("email").in_("section_id", section_ids).execute()

        all_emails = {}
        for p in parents_res.data:
            email = (p.get("email") or "").strip().lower()
            if email and email not in all_emails:
                all_emails[email] = {"type": "parent", "token": p["unsubscribe_token"]}
        for c in chefs_res.data:
            email = (c.get("email") or "").strip().lower()
            if email and email not in all_emails:
                all_emails[email] = {"type": "chef", "token": None}

        if not all_emails:
            raise HTTPException(status_code=404, detail="Aucun membre trouvé.")

        recipients = []
        for email, info in all_emails.items():
            if info["type"] == "parent":
                link = unsubscribe_link(info["token"])
                footer = f'Désinscription (Espace Parent) : <a href="{link}" style="color: #1E3A8A;">cliquez ici</a>.'
            else:
                footer = "Vous recevez ceci en tant que Staff."

            html_content = f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e0e0e0; border-radius: 10px;">
                <h3 style="color: #1E3A8A; margin-top: 0;">Communiqué du Staff d'Unité</h3>
                <div style="white-space: pre-wrap; font-size: 15px; color: #333; line-height: 1.5;">{safe_message}</div>
                <br><br>
                <hr style="border: none; border-top: 1px solid #eaeaea; margin-top: 20px; margin-bottom: 20px;">
                <p style="font-size: 11px; color: gray; text-align: center; margin: 0;">
                    Cet e-mail général a été envoyé à tous les membres de <strong>{safe_unite_nom}</strong>.<br>{footer}
                </p>
            </div>
            """
            recipients.append((email, html_content))

        result = send_brevo_batch(
            f"unit unite={payload.unite_id}", f"Staff d'Unité {unite_nom}", payload.subject, recipients, payload.attachment
        )
        return batch_result_response(result, "l'unité (staffs et parents)")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("[API ERROR /send-unit-newsletter] %s", e)
        raise HTTPException(status_code=500, detail="Une erreur interne est survenue.")


@app.post("/api/v1/send-superadmin-section-newsletter")
def send_superadmin_section_newsletter(
    payload: SuperAdminSectionEmailRequest, current_email: str = Depends(get_current_user)
):
    try:
        enforce_rate_limit(f"superadmin_section:{current_email}", max_requests=3, window_seconds=3600)
        admin_check = (
            supabase.table("superadmins")
            .select("id")
            .eq("email", current_email)
            .eq("unite_id", payload.unite_id)
            .execute()
        )
        if not admin_check.data:
            raise HTTPException(status_code=403, detail="Accès refusé : vous n'êtes pas Chef de cette Unité.")

        sec_check = (
            supabase.table("sections")
            .select("id")
            .eq("id", payload.section_id)
            .eq("unite_id", payload.unite_id)
            .execute()
        )
        if not sec_check.data:
            raise HTTPException(status_code=403, detail="Section hors de votre unité.")

        sec_nom, unite_nom = get_section_and_unit_names(payload.section_id)
        safe_sec_nom = safe_html(sec_nom)
        safe_unite_nom = safe_html(unite_nom)
        safe_message = safe_html(payload.message)

        parents_res = (
            supabase.table("newsletter_subscribers")
            .select("email, unsubscribe_token")
            .eq("section_id", payload.section_id)
            .eq("is_subscribed", True)
            .execute()
        )
        chefs_res = supabase.table("admins").select("email").eq("section_id", payload.section_id).execute()

        all_emails = {}
        for p in parents_res.data:
            email = (p.get("email") or "").strip().lower()
            if email and email not in all_emails:
                all_emails[email] = {"type": "parent", "token": p["unsubscribe_token"]}
        for c in chefs_res.data:
            email = (c.get("email") or "").strip().lower()
            if email and email not in all_emails:
                all_emails[email] = {"type": "chef", "token": None}

        if not all_emails:
            raise HTTPException(status_code=404, detail="Aucun membre trouvé dans la section.")

        recipients = []
        for email, info in all_emails.items():
            if info["type"] == "parent":
                link = unsubscribe_link(info["token"])
                footer = f'Désinscription : <a href="{link}" style="color: #1E3A8A;">cliquez ici</a>.'
            else:
                footer = f"Vous recevez ceci en tant que Staff de la {safe_sec_nom}."

            html_content = f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e0e0e0; border-radius: 10px;">
                <h3 style="color: #1E3A8A; margin-top: 0;">Message du Staff d'Unité ({safe_sec_nom})</h3>
                <div style="white-space: pre-wrap; font-size: 15px; color: #333; line-height: 1.5;">{safe_message}</div>
                <br><br>
                <hr style="border: none; border-top: 1px solid #eaeaea; margin-top: 20px; margin-bottom: 20px;">
                <p style="font-size: 11px; color: gray; text-align: center; margin: 0;">
                    Envoyé par les Chefs d'Unité de <strong>{safe_unite_nom}</strong>.<br>{footer}
                </p>
            </div>
            """
            recipients.append((email, html_content))

        result = send_brevo_batch(
            f"superadmin-section section={payload.section_id}",
            f"Staff d'Unité {unite_nom}",
            f"[{sec_nom}] {payload.subject}",
            recipients,
        )
        return batch_result_response(result, f"la {sec_nom}")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("[API ERROR /send-superadmin-section-newsletter] %s", e)
        raise HTTPException(status_code=500, detail="Une erreur interne est survenue.")


@app.post("/api/v1/reset-year")
def reset_year(payload: ResetYearRequest, current_email: str = Depends(get_current_user)):
    try:
        enforce_rate_limit(f"reset:{current_email}", max_requests=2, window_seconds=3600)
        admin_check = (
            supabase.table("superadmins")
            .select("id")
            .eq("email", current_email)
            .eq("unite_id", payload.unite_id)
            .execute()
        )
        if not admin_check.data:
            raise HTTPException(status_code=403, detail="Accès refusé : vous n'êtes pas Chef de cette Unité.")

        sections_res = supabase.table("sections").select("id").eq("unite_id", payload.unite_id).execute()
        section_ids = [s["id"] for s in sections_res.data]

        if not section_ids:
            return {"status": "success", "message": "Aucune section à réinitialiser pour cette unité."}

        events_res = supabase.table("events").select("id").in_("section_id", section_ids).execute()
        event_ids = [e["id"] for e in events_res.data]

        if event_ids:
            supabase.table("absences").delete().in_("event_id", event_ids).execute()
            supabase.table("events").delete().in_("id", event_ids).execute()

        supabase.table("admins").delete().in_("section_id", section_ids).execute()
        supabase.table("newsletter_subscribers").update({"is_subscribed": False}).in_("section_id", section_ids).execute()

        return {
            "status": "success",
            "message": "L'année scoute a été clôturée ! Les calendriers, absences et anciens staffs ont été purgés. Les enfants, parents et PDF sont conservés.",
        }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[API ERROR /reset-year] {e}")
        raise HTTPException(status_code=500, detail="Erreur lors de la réinitialisation de l'unité.")