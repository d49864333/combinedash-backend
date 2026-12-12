from typing import Optional, Tuple
from fastapi import Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.deps import AuthContext, get_current_auth
from app.database.session import get_db
from app.models.core_ar import Organization
from app.models.smm import SmmOrganization, SmmUser, SmmUserOrganization

SUPPORTED_SMM_PLATFORMS = ("instagram", "facebook", "youtube")


def resolve_smm_org_id(
    db: Session,
    auth: AuthContext,
    *,
    create_if_missing: bool = False,
) -> Optional[int]:
    """Strictly resolve the SMM organization belonging to the authenticated AR organization."""
    if not auth.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Organization context is required")

    ar_org = db.query(Organization).filter(Organization.id == auth.organization_id).first()
    if not ar_org:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid organization context")

    ar_slug = f"ar-{ar_org.id}"
    smm_org = (
        db.query(SmmOrganization)
        .filter((SmmOrganization.slug == ar_slug) | (SmmOrganization.slug == ar_org.slug))
        .first()
    )
    if smm_org:
        return smm_org.id

    # Check if an existing SmmOrganization is explicitly tagged for this AR organization
    for cand in db.query(SmmOrganization).all():
        if isinstance(cand.settings, dict) and cand.settings.get("ar_organization_id") == ar_org.id:
            return cand.id

    if not create_if_missing:
        return None

    smm_org = SmmOrganization(
        name=ar_org.name,
        slug=ar_slug,
        settings={"ar_organization_id": ar_org.id},
        is_active=bool(ar_org.is_active),
    )
    db.add(smm_org)
    db.commit()
    db.refresh(smm_org)
    return smm_org.id


def get_smm_context(
    auth: AuthContext = Depends(get_current_auth),
    db: Session = Depends(get_db),
) -> Tuple[int, int]:
    """Map unified AR AuthContext to an isolated (smm_user_id, smm_org_id)."""
    smm_org_id = resolve_smm_org_id(db, auth, create_if_missing=True)
    assert smm_org_id is not None

    smm_user = db.query(SmmUser).filter(SmmUser.email == auth.email).first()
    if not smm_user:
        smm_user = SmmUser(
            email=auth.email,
            hashed_password="",
            full_name=auth.email.split("@")[0],
            role=auth.role or "admin",
            organization_id=smm_org_id,
        )
        db.add(smm_user)
        db.flush()
        db.add(SmmUserOrganization(user_id=smm_user.id, organization_id=smm_org_id, role=smm_user.role, is_default=True))
        db.commit()
        return smm_user.id, smm_org_id

    if smm_user.organization_id != smm_org_id:
        smm_user.organization_id = smm_org_id
        db.commit()
    return smm_user.id, smm_org_id
