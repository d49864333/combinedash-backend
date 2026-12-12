from typing import Any, Dict, Optional
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.security import decode_access_token
from app.database.session import get_db
from app.models.core_ar import User

bearer_scheme = HTTPBearer(auto_error=False)


class AuthContext:
    def __init__(self, user_id: str, email: str, role: str, organization_id: str):
        self.user_id = user_id
        self.email = email
        self.role = role
        self.organization_id = organization_id


def get_current_auth(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> AuthContext:
    if not creds or not creds.credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    try:
        payload = decode_access_token(creds.credentials)
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")

    user_id = str(payload.get("userId") or payload.get("sub") or "")
    email = str(payload.get("email") or "")
    role = str(payload.get("role") or "support_agent")
    org_id = str(payload.get("organizationId") or "")

    if not org_id and user_id:
        user = db.query(User).filter(User.id == user_id).first()
        if user:
            org_id = user.organization_id
            role = user.role
            email = user.email

    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload")

    return AuthContext(user_id=user_id, email=email, role=role, organization_id=org_id)


def require_roles(*allowed_roles: str):
    def _checker(auth: AuthContext = Depends(get_current_auth)) -> AuthContext:
        if auth.role not in allowed_roles and auth.role != "super_admin":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
        return auth
    return _checker
