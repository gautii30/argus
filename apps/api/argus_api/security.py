import hashlib
import hmac

from fastapi import Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from argus_api.approvals import VerifiedActor
from argus_api.config import LOCAL_DEFAULT_ACTOR_TOKEN, LOCAL_DEFAULT_PROJECT_KEY
from argus_api.models import ActorCredential, Project


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()


def authenticate_project(
    session: Session, authorization: str | None, *, reject_local_defaults: bool = False
) -> Project:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    provided = authorization.removeprefix("Bearer ").strip()
    if reject_local_defaults and provided == LOCAL_DEFAULT_PROJECT_KEY:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    provided_hash = hash_api_key(provided)
    projects = session.scalars(select(Project)).all()
    for project in projects:
        if hmac.compare_digest(project.api_key_hash, provided_hash):
            return project
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")


def authenticate_actor(
    session: Session,
    project_id: str,
    actor_token: str | None,
    *,
    reject_local_defaults: bool = False,
) -> VerifiedActor:
    """Resolve an opaque actor credential; actor ids from request bodies are never trusted."""
    if not actor_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing actor credential"
        )
    if reject_local_defaults and actor_token.strip() == LOCAL_DEFAULT_ACTOR_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid actor credential"
        )
    provided_hash = hash_api_key(actor_token.strip())
    credentials = session.scalars(
        select(ActorCredential).where(ActorCredential.project_id == project_id)
    ).all()
    for credential in credentials:
        if hmac.compare_digest(credential.credential_hash, provided_hash):
            return VerifiedActor(project_id, credential.actor_id, "server_actor_credential")
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid actor credential")


def authorization_header(authorization: str | None = Header(default=None)) -> str | None:
    return authorization
