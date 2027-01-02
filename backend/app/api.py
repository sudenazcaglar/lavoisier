"""Same-origin private browser API. The authenticated session supplies scope."""

from dataclasses import dataclass
from threading import Lock
import time
import re
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from .access import AccessDenied, AccessInputError, SESSION_SECONDS, normalize_email
from .catalog_sources import MAX_FILE_BYTES, SourceValidationError
from .ingestion_service import MAX_BATCH_BYTES, Upload, submit_ingestion
from .sql_data import QuotaDenied, SqlDataError

router=APIRouter(prefix="/api")


@dataclass
class Services:
    access: object
    review: object
    ingestion: object | None = None
    storage: object | None = None
    email_sender: object | None = None
    showrooms: object | None = None
    assistant: object | None = None


class Input(BaseModel):
    model_config=ConfigDict(extra="forbid",hide_input_in_errors=True)


class TokenInput(Input):
    token: StrictStr=Field(max_length=108)


class InviteInput(Input):
    label: StrictStr=Field(min_length=1,max_length=160)
    days: int=Field(default=7,ge=1,le=30,strict=True)
    email: StrictStr | None=Field(default=None,max_length=254)


class TrialInput(Input):
    enabled: bool=Field(strict=True)


class EmailInput(Input):
    email: StrictStr=Field(max_length=254)


class CodeInput(EmailInput):
    challenge_id: UUID
    code: StrictStr=Field(pattern=r"^[0-9]{6}$")


class RevisionInput(Input):
    revision: StrictStr=Field(pattern=r"^[0-9a-fA-F]{16}$")


class EditInput(RevisionInput):
    fields: dict[str,StrictStr | None] | None=None
    attributes: dict[str,StrictStr] | None=None
    decisions: dict[str,Literal["confirm","dismiss"]] | None=None


class PhotoInput(RevisionInput):
    source_ids: list[UUID]=Field(max_length=10)
    dismiss: list[StrictStr]=Field(default_factory=list,max_length=10)


class VariantInput(Input):
    id: UUID | None=None
    title: StrictStr=Field(min_length=1,max_length=160)
    sku: StrictStr | None=None
    price_amount: StrictStr | None=None
    currency: StrictStr | None=None
    attributes: dict[str,StrictStr]=Field(default_factory=dict)
    proposal_index: int | None=Field(default=None,ge=0,strict=True)


class VariantsInput(RevisionInput):
    variants: list[VariantInput]=Field(max_length=12)
    review_proposals: dict[int,Literal["confirm","dismiss"]]=Field(default_factory=dict)


class ApprovalInput(Input):
    selections: dict[UUID,StrictStr]=Field(min_length=1,max_length=100)


def services(request: Request):
    result=getattr(request.app.state,"services",None)
    if result is None:
        raise HTTPException(503,"Browser access is not configured.")
    return result


def cookie_name(request):
    return "__Host-lavoisier-session" if request.app.state.settings.public_origin.startswith("https://") else "lavoisier_session"


def require_origin(request: Request):
    # Require the configured exact browser origin on all state changes,
    # including login/logout. Never derive it from Host or forwarded headers.
    origin=request.app.state.settings.public_origin
    if not origin or request.headers.get("origin")!=origin:
        raise HTTPException(403,"Request origin is not allowed.")


class AuthThrottle:
    """Small per-process, bounded auth request limiter; durable OTP attempts
    and grant uniqueness remain in SQL. No trust in client-supplied IP headers.
    """
    def __init__(self, *, clock=time.monotonic, total_limit=120, peer_limit=15):
        self._clock=clock
        self._total_limit=total_limit
        self._peer_limit=peer_limit
        self._lock=Lock()
        self._window=-1
        self._total=0
        self._peers={}

    def check(self,peer):
        window=int(self._clock()//60)
        with self._lock:
            if window!=self._window:
                self._window=window
                self._total=0
                self._peers.clear()
            if self._total>=self._total_limit or self._peers.get(peer,0)>=self._peer_limit:
                raise HTTPException(429,"Too many access attempts. Try again shortly.")
            self._total+=1
            self._peers[peer]=self._peers.get(peer,0)+1


def limit_auth(request: Request):
    peer=request.client.host if request.client is not None else "unknown"
    request.app.state.auth_throttle.check(peer)


def identity(request: Request, svc=Depends(services)):
    return svc.access.authenticate(request.cookies.get(cookie_name(request)))


def owner(session=Depends(identity)):
    if session.kind!="owner":
        raise HTTPException(403,"Owner access is required.")
    return session


def _cookie(request,response,token):
    response.set_cookie(cookie_name(request),token,max_age=SESSION_SECONDS,
        httponly=True,secure=request.app.state.settings.public_origin.startswith("https://"),
        samesite="lax",path="/")
    return {"signed_in":True}


def _revision(value):
    if not isinstance(value,str) or not re.fullmatch(r"[0-9a-fA-F]{16}",value):
        raise AccessInputError("Invalid product revision.")
    return bytes.fromhex(value)


@router.post("/access/invite",dependencies=[Depends(require_origin),Depends(limit_auth)])
def redeem_invite(body:TokenInput,request:Request,response:Response,svc=Depends(services)):
    return _cookie(request,response,svc.access.redeem_invite(body.token))


@router.post("/access/owner",dependencies=[Depends(require_origin),Depends(limit_auth)])
def redeem_owner(body:TokenInput,request:Request,response:Response,svc=Depends(services)):
    return _cookie(request,response,svc.access.redeem_owner(body.token))


@router.post("/access/email/request",dependencies=[Depends(require_origin),Depends(limit_auth)])
def request_email(body:EmailInput,svc=Depends(services)):
    if svc.email_sender is None:
        raise HTTPException(503,"Email access is not configured.")
    email=normalize_email(body.email)
    cid,code=svc.access.begin_email_challenge(email)
    if code is not None:
        try:
            # The sender must be explicitly wired by the hosted integration.
            # Do not disclose delivery outcomes or the code to the browser.
            svc.email_sender.send_code(email,code)
        except Exception:
            pass
    return {"challenge_id":str(cid)}


@router.post("/access/email/verify",dependencies=[Depends(require_origin),Depends(limit_auth)])
def verify_email(body:CodeInput,request:Request,response:Response,svc=Depends(services)):
    if svc.email_sender is None:
        raise HTTPException(503,"Email access is not configured.")
    return _cookie(request,response,svc.access.verify_email(body.email,body.challenge_id,body.code))


@router.get("/access/session")
def session_info(request:Request,session=Depends(identity),svc=Depends(services)):
    return {"workspace_id":str(session.workspace_id),"kind":session.kind,
            "ingestion_enabled":bool(request.app.state.settings.hosted_ingestion_enabled and svc.ingestion and svc.storage),
            "email_enabled":svc.email_sender is not None,"showrooms_enabled":svc.showrooms is not None,
            "sharing_enabled":bool(request.app.state.settings.public_showrooms_enabled and svc.showrooms),
            "assistant_enabled":assistant_available(request,session,svc)}


@router.post("/access/logout",dependencies=[Depends(require_origin)])
def logout(request:Request,response:Response,session=Depends(identity),svc=Depends(services)):
    svc.access.logout(session)
    response.delete_cookie(cookie_name(request),path="/",secure=request.app.state.settings.public_origin.startswith("https://"),
                           httponly=True,samesite="lax")
    return {"signed_in":False}


@router.post("/admin/invitations",dependencies=[Depends(require_origin)])
def create_invite(body:InviteInput,request:Request,session=Depends(owner),svc=Depends(services)):
    if body.email is not None and svc.email_sender is None:
        raise HTTPException(503,"Email access is not configured.")
    result=svc.access.create_private_invite(session,body.label,days=body.days,email=body.email)
    token=result.pop("invite_token")
    # Use a fragment, never a server-visible query parameter. The client
    # exchanges the code only after the visitor explicitly starts.
    result["invite_url"]=request.app.state.settings.public_origin+"/#invite="+token if token else None
    return result


@router.post("/admin/invitations/{workspace_id}/{grant_id}/revoke",dependencies=[Depends(require_origin)])
def revoke_invite(workspace_id:UUID,grant_id:UUID,session=Depends(owner),svc=Depends(services)):
    svc.access.revoke(session,workspace_id,grant_id)
    return {"revoked":True}


@router.get("/admin/github-trial")
def trial_state(session=Depends(owner),svc=Depends(services)):
    return {"enabled":svc.access.github_trial_state(session),"oauth_ready":False}


@router.patch("/admin/github-trial",dependencies=[Depends(require_origin)])
def trial_setting(body:TrialInput,session=Depends(owner),svc=Depends(services)):
    # No OAuth callback is mounted yet. Enable will fail closed; disable is
    # safe even if an earlier environment mistakenly had trials enabled.
    return {"enabled":svc.access.set_github_trial(session,body.enabled,oauth_ready=False)}


@router.get("/products")
def products(limit:int=100,offset:int=0,session=Depends(identity),svc=Depends(services)):
    return svc.review.list_products(session.workspace_id,limit=limit,offset=offset)


@router.post("/products/approve",dependencies=[Depends(require_origin)])
def approve(body:ApprovalInput,session=Depends(identity),svc=Depends(services)):
    return svc.review.approve_ready(session.workspace_id,{k:_revision(v) for k,v in body.selections.items()})


@router.get("/products/{product_id}")
def product(product_id:UUID,session=Depends(identity),svc=Depends(services)):
    return svc.review.get_product(session.workspace_id,product_id)


@router.patch("/products/{product_id}",dependencies=[Depends(require_origin)])
def edit(product_id:UUID,body:EditInput,session=Depends(identity),svc=Depends(services)):
    return svc.review.save(session.workspace_id,product_id,_revision(body.revision),fields=body.fields,
                           attributes=body.attributes,decisions=body.decisions)


@router.put("/products/{product_id}/photos",dependencies=[Depends(require_origin)])
def photos(product_id:UUID,body:PhotoInput,session=Depends(identity),svc=Depends(services)):
    return svc.review.save_photos(session.workspace_id,product_id,_revision(body.revision),body.source_ids,dismiss=body.dismiss)


@router.put("/products/{product_id}/variants",dependencies=[Depends(require_origin)])
def variants(product_id:UUID,body:VariantsInput,session=Depends(identity),svc=Depends(services)):
    return svc.review.save_variants(session.workspace_id,product_id,_revision(body.revision),
        [v.model_dump() for v in body.variants],review_proposals=body.review_proposals)


@router.get("/photos")
def photo_sources(limit:int=100,offset:int=0,session=Depends(identity),svc=Depends(services)):
    return svc.review.list_photo_sources(session.workspace_id,limit=limit,offset=offset)


@router.get("/photos/{source_id}")
def photo_preview(source_id:UUID,session=Depends(identity),svc=Depends(services)):
    image=svc.review.preview_photo(session.workspace_id,source_id)
    return Response(image,media_type="image/jpeg")


@router.get("/ingestion/{run_id}")
def ingestion_status(run_id:UUID,session=Depends(identity),svc=Depends(services)):
    if svc.ingestion is None:
        raise HTTPException(503,"Catalog ingestion is not configured.")
    return svc.ingestion.run_status(session.workspace_id,session.grant_id,run_id)


@router.post("/ingestion",status_code=202,dependencies=[Depends(require_origin)])
async def upload_catalog(request:Request,session=Depends(identity),svc=Depends(services)):
    # The hosted worker and its pricing plan must be explicitly enabled.
    # Never enqueue work when there is no approved active billing allowance.
    if not request.app.state.settings.hosted_ingestion_enabled or svc.ingestion is None or svc.storage is None:
        raise HTTPException(503,"Catalog ingestion is not enabled.")
    await run_in_threadpool(svc.ingestion.require_submission_allowance,session.workspace_id,session.grant_id)
    if not request.headers.get("content-type","").lower().startswith("multipart/form-data;"):
        raise HTTPException(415,"Upload files as multipart form data.")
    try:
        async with request.form(max_files=10,max_fields=0,max_part_size=MAX_FILE_BYTES) as form:
            uploads=[]
            total=0
            for field,item in form.multi_items():
                if field!="files" or not isinstance(item,UploadFile) or not item.filename:
                    raise SourceValidationError("Choose catalog files.")
                data=await item.read(MAX_FILE_BYTES+1)
                total+=len(data)
                if not 1<=len(data)<=MAX_FILE_BYTES or total>MAX_BATCH_BYTES:
                    raise SourceValidationError("Upload up to ten files totaling at most 50 MiB.")
                uploads.append(Upload(item.filename,data))
            submission=await run_in_threadpool(submit_ingestion,workspace_id=session.workspace_id,
                grant_id=session.grant_id,uploads=uploads,store=svc.ingestion,storage=svc.storage)
    except SourceValidationError:
        raise
    return {"run_id":str(submission.run_id),"enqueue_confirmed":submission.enqueue_confirmed}


# Showroom releases are private until a separately approved public visitor
# boundary is configured. All routes use the same workspace identity.
class ShowroomCreate(Input):
    title: StrictStr = Field(min_length=1, max_length=200)
    description: StrictStr | None = Field(default=None, max_length=2000)


class ShowroomEdit(ShowroomCreate, RevisionInput):
    product_ids: list[UUID] = Field(max_length=100)


class ShowroomRelease(RevisionInput):
    product_revisions: dict[StrictStr, StrictStr] = Field(min_length=1, max_length=100)


def showroom_service(svc=Depends(services)):
    if svc.showrooms is None:
        raise HTTPException(503, "Showrooms are not configured.")
    return svc.showrooms


@router.get("/showrooms")
def showrooms(session=Depends(identity), store=Depends(showroom_service)):
    return store.list_rooms(session.workspace_id)


@router.post("/showrooms",status_code=201,dependencies=[Depends(require_origin)])
def create_showroom(body:ShowroomCreate,session=Depends(identity),store=Depends(showroom_service)):
    return store.create_room(session.workspace_id,body.title,body.description)


@router.get("/showrooms/{room_id}")
def showroom(room_id:UUID,session=Depends(identity),store=Depends(showroom_service)):
    return store.get_room(session.workspace_id,room_id)


@router.put("/showrooms/{room_id}",dependencies=[Depends(require_origin)])
def save_showroom(room_id:UUID,body:ShowroomEdit,session=Depends(identity),store=Depends(showroom_service)):
    return store.save_room(session.workspace_id,room_id,_revision(body.revision),body.title,body.description,body.product_ids)


@router.get("/showrooms/{room_id}/preview")
def preview_showroom(room_id:UUID,session=Depends(identity),store=Depends(showroom_service)):
    return store.preview(session.workspace_id,room_id)


@router.post("/showrooms/{room_id}/release",status_code=201,dependencies=[Depends(require_origin)])
def release_showroom(room_id:UUID,body:ShowroomRelease,session=Depends(identity),store=Depends(showroom_service)):
    return store.release(session.workspace_id,room_id,_revision(body.revision),body.product_revisions)


@router.get("/showrooms/{room_id}/release")
def current_showroom_release(room_id:UUID,session=Depends(identity),store=Depends(showroom_service)):
    return store.get_release(session.workspace_id,room_id)


@router.get("/showrooms/{room_id}/releases/{release_id}/items/{item_id}/photos/{index}")
def showroom_release_photo(room_id:UUID,release_id:UUID,item_id:UUID,index:int,session=Depends(identity),store=Depends(showroom_service)):
    return Response(store.release_photo(session.workspace_id,room_id,release_id,item_id,index),media_type="image/jpeg")


@router.get("/showrooms/{room_id}/preview/items/{product_id}/photos/{index}")
def showroom_preview_photo(room_id:UUID,product_id:UUID,index:int,session=Depends(identity),store=Depends(showroom_service)):
    return Response(store.preview_photo(session.workspace_id,room_id,product_id,index),media_type="image/jpeg")


class SharingInput(Input):
    release_id: UUID
    days: int = Field(default=7, ge=1, le=30, strict=True)


class InquiryItem(Input):
    item_id: UUID
    quantity: int = Field(ge=1, le=1000, strict=True)


class InquiryInput(Input):
    request_id: UUID
    release_id: UUID
    name: StrictStr = Field(min_length=1,max_length=160)
    email: StrictStr = Field(min_length=1,max_length=254)
    company: StrictStr | None = Field(default=None,max_length=160)
    message: StrictStr | None = Field(default=None,max_length=2000)
    consent: bool = Field(strict=True)
    items: list[InquiryItem] = Field(min_length=1,max_length=10)


def require_sharing(request: Request):
    if not request.app.state.settings.public_showrooms_enabled:
        raise HTTPException(404, "Showroom not available.")


def visitor_limit(request: Request):
    require_sharing(request)
    request.app.state.visitor_throttle.check(request.client.host if request.client else "unknown")


def inquiry_limit(request: Request):
    require_sharing(request)
    if not request.app.state.settings.public_inquiries_enabled:
        raise HTTPException(404, "Requests are not available.")
    request.app.state.inquiry_throttle.check(request.client.host if request.client else "unknown")


@router.get("/showrooms/{room_id}/sharing",dependencies=[Depends(require_sharing)])
def sharing_status(room_id:UUID,session=Depends(identity),store=Depends(showroom_service)):
    return store.sharing_status(session.workspace_id,room_id)


@router.post("/showrooms/{room_id}/sharing",dependencies=[Depends(require_origin),Depends(require_sharing)])
def create_sharing(room_id:UUID,body:SharingInput,session=Depends(identity),store=Depends(showroom_service)):
    return store.set_sharing(session.workspace_id,room_id,body.release_id,body.days)


@router.delete("/showrooms/{room_id}/sharing",dependencies=[Depends(require_origin)])
def revoke_sharing(room_id:UUID,session=Depends(identity),store=Depends(showroom_service)):
    # Revocation remains available even while the global public gate is closed.
    return store.set_sharing(session.workspace_id,room_id,None)


@router.get("/showrooms/{room_id}/inquiries")
def room_inquiries(room_id:UUID,session=Depends(identity),store=Depends(showroom_service)):
    return store.list_inquiries(session.workspace_id,room_id)


@router.get("/public/showrooms/{slug}",dependencies=[Depends(visitor_limit)])
def public_showroom(slug:str,request:Request,store=Depends(showroom_service)):
    return {**store.public_release(slug),"inquiries_enabled":request.app.state.settings.public_inquiries_enabled}


@router.get("/public/showrooms/{slug}/items/{item_id}/photos/{index}",dependencies=[Depends(visitor_limit)])
def public_showroom_photo(slug:str,item_id:UUID,index:int,store=Depends(showroom_service)):
    return Response(store.public_photo(slug,item_id,index),media_type="image/jpeg")


@router.post("/public/showrooms/{slug}/inquiries",status_code=201,
             dependencies=[Depends(inquiry_limit),Depends(require_origin)])
def public_inquiry(slug:str,body:InquiryInput,store=Depends(showroom_service)):
    if not body.consent:
        raise HTTPException(422,"Consent is required to submit a request.")
    return store.submit_inquiry(slug,body.release_id,body.request_id,body.name,body.email,
                                body.company,body.message,[(i.item_id,i.quantity) for i in body.items])


class AssistantInput(Input):
    release_id: UUID
    question: StrictStr = Field(min_length=1,max_length=1000)
    request_key: UUID
    focus_ids: list[UUID] = Field(default_factory=list,max_length=10)


def assistant_gate(request: Request):
    if not request.app.state.settings.showroom_assistant_enabled:
        raise HTTPException(404,"Assistant is not available.")


def assistant_available(request,session,svc):
    if (not request.app.state.settings.showroom_assistant_enabled or svc.assistant is None
            or session.kind not in ("owner","private_link","private_email")):
        return False
    try:
        return bool(svc.assistant.available(session))
    except SqlDataError:
        # If schema, policy, or database is unavailable, preserve normal browsing.
        return False


@router.post("/showrooms/{room_id}/assistant",dependencies=[Depends(assistant_gate),Depends(require_origin)])
def ask_showroom(room_id:UUID,body:AssistantInput,request:Request,session=Depends(identity),svc=Depends(services)):
    if svc.assistant is None or session.kind not in ("owner","private_link","private_email"):
        raise HTTPException(404,"Assistant is not available.")
    request.app.state.assistant_throttle.check(request.client.host if request.client else "unknown")
    try:
        return svc.assistant.ask(session,room_id,body.release_id,body.question,body.request_key,tuple(body.focus_ids))
    except QuotaDenied:
        raise HTTPException(429,"Assistant allowance is unavailable.") from None
