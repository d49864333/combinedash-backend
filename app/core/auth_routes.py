from datetime import datetime, timezone
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr
from sqlalchemy.orm import Session

from app.core.deps import AuthContext, get_current_auth
from app.core.security import create_access_token, decode_access_token, hash_password, verify_password
from app.database.session import get_db
from app.models.core_ar import Organization, User
from app.models.smm import SmmOrganization, SmmUser, SmmUserOrganization

router = APIRouter(prefix="/auth", tags=["Auth"])


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class RegisterRequest(BaseModel):
    name: str
    email: EmailStr
    password: str
    organizationName: str


class RefreshRequest(BaseModel):
    refreshToken: Optional[str] = None
    refresh_token: Optional[str] = None


class ChangePasswordRequest(BaseModel):
    currentPassword: str
    newPassword: str


@router.post("/login")
def login(body: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == body.email.strip().lower()).first()
    if not user or not verify_password(body.password, user.password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is disabled")
    if user.role != "super_admin":
        org = db.query(Organization).filter(Organization.id == user.organization_id).first()
        if org and not org.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Organization is suspended")

    user.last_login_at = datetime.now(timezone.utc)
    db.commit()

    payload = {
        "userId": user.id,
        "email": user.email,
        "role": user.role,
        "organizationId": user.organization_id,
    }
    access_token = create_access_token(payload, expires_minutes=60)
    refresh_token = create_access_token({**payload, "type": "refresh"}, expires_minutes=60 * 24 * 7)
    return {
        "success": True,
        "data": {
            "accessToken": access_token,
            "refreshToken": refresh_token,
            "user": {
                "id": user.id,
                "name": user.name,
                "email": user.email,
                "role": user.role,
                "organizationId": user.organization_id,
            },
        },
    }


@router.post("/refresh")
def refresh_tokens(body: RefreshRequest, db: Session = Depends(get_db)):
    token = (body.refreshToken or body.refresh_token or "").strip()
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token is required")
    try:
        decoded = decode_access_token(token)
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired refresh token")
    if decoded.get("type") != "refresh":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token type")
    user_id = decoded.get("userId") or decoded.get("sub")
    user = db.query(User).filter(User.id == user_id).first() if user_id else None
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
    if user.role != "super_admin":
        org = db.query(Organization).filter(Organization.id == user.organization_id).first()
        if org and not org.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Organization is suspended")
    payload = {
        "userId": user.id,
        "sub": user.id,
        "organizationId": user.organization_id,
        "role": user.role,
        "email": user.email,
    }
    access_token = create_access_token(payload, expires_minutes=60)
    new_refresh_token = create_access_token({**payload, "type": "refresh"}, expires_minutes=60 * 24 * 7)
    return {
        "success": True,
        "data": {
            "accessToken": access_token,
            "refreshToken": new_refresh_token,
            "user": {
                "id": user.id,
                "name": user.name,
                "email": user.email,
                "role": user.role,
                "organizationId": user.organization_id,
            },
        },
    }


@router.post("/signup", status_code=201)
@router.post("/register", status_code=201)
def register(body: RegisterRequest, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=400, detail="Email already registered")

    slug = "".join(c if c.isalnum() else "-" for c in body.organizationName.lower()).strip("-") or "org"
    org = Organization(name=body.organizationName.strip(), slug=f"{slug}-{int(datetime.now(timezone.utc).timestamp())}", owner_email=email)
    db.add(org)
    db.flush()

    user = User(
        organization_id=org.id,
        name=body.name.strip(),
        email=email,
        password=hash_password(body.password),
        role="org_admin",
    )
    db.add(user)
    smm_org = SmmOrganization(
        name=org.name,
        slug=f"ar-{org.id}",
        settings={"ar_organization_id": org.id},
        is_active=True,
    )
    db.add(smm_org)
    db.flush()
    smm_user = SmmUser(
        email=email,
        hashed_password="",
        full_name=body.name.strip(),
        role="org_admin",
        organization_id=smm_org.id,
    )
    db.add(smm_user)
    db.flush()
    db.add(SmmUserOrganization(user_id=smm_user.id, organization_id=smm_org.id, role="org_admin", is_default=True))
    db.commit()
    db.refresh(user)

    payload = {"userId": user.id, "email": user.email, "role": user.role, "organizationId": org.id}
    return {
        "success": True,
        "data": {
            "accessToken": create_access_token(payload, expires_minutes=60),
            "refreshToken": create_access_token({**payload, "type": "refresh"}, expires_minutes=60 * 24 * 7),
            "user": {"id": user.id, "name": user.name, "email": user.email, "role": user.role, "organizationId": org.id},
        },
    }


@router.get("/me")
def me(auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == auth.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {
        "success": True,
        "data": {
            "id": user.id,
            "name": user.name,
            "email": user.email,
            "role": user.role,
            "organizationId": user.organization_id,
        },
    }


@router.post("/logout")
def logout():
    return {"success": True}


@router.post("/logout-all-devices")
def logout_all_devices(auth: AuthContext = Depends(get_current_auth)):
    return {"success": True}


@router.post("/change-password")
def change_password(body: ChangePasswordRequest, auth: AuthContext = Depends(get_current_auth), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == auth.user_id).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if not verify_password(body.currentPassword, user.password):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect")
    if len(body.newPassword) < 6:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="New password must be at least 6 characters")
    user.password = hash_password(body.newPassword)
    db.commit()
    return {"success": True}
