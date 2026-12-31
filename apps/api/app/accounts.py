"""Local administrator provisioning, sessions and project membership management."""

import getpass
import hashlib
import secrets
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.exc import IntegrityError

from apps.api.app import access as acl
from apps.api.app import models as m
from apps.api.app.api.dependencies import DbSession
from apps.api.app.regressions import suspend

router = APIRouter(prefix="/api/auth", tags=["identity"])
Current = Annotated[acl.Actor, Depends(acl.principal)]
TTL = 8 * 3600


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Login(Strict):
    username: str = Field(pattern=r"^[\w.-]{1,64}$")
    password: SecretStr = Field(max_length=256)


class NewUser(Login):
    can_create: bool = False


class Update(Strict):
    enabled: bool | None = None
    can_create: bool | None = None
    password: SecretStr | None = Field(None, max_length=256)


class ChangePassword(Strict):
    previous: SecretStr = Field(max_length=256)
    password: SecretStr = Field(max_length=256)


class Grant(Strict):
    username: str
    role: Literal["viewer", "editor", "reviewer", "manager", "remove"]


def derive(raw, salt):
    return hashlib.scrypt(
        raw.encode(), salt=salt, n=32768, r=8, p=3, dklen=32, maxmem=64 * 1024**2
    ).hex()


def hash_password(raw):
    if not 12 <= len(raw.strip()) <= 256:
        raise HTTPException(422, "密码须为 12 至 256 个字符")
    salt = secrets.token_bytes(16)
    return salt.hex() + "." + derive(raw, salt)


def verify(raw, stored):
    salt, expected = stored.split(".") if stored else ("00" * 16, "00" * 32)
    return secrets.compare_digest(derive(raw, bytes.fromhex(salt)), expected)


def bootstrap(db, username, password):
    data = Login(username=username, password=password)
    if db.query(m.SiteUser.id).first():
        raise ValueError("已有账号，不能重复初始化")
    db.add(
        m.SiteUser(id=1, username=data.username, password_hash=hash_password(password), admin=True)
    )
    db.commit()


def require_admin(actor):
    if not actor.admin:
        raise HTTPException(403, "需要站点管理员")


def public(user):
    return {
        "id": user.id,
        "username": user.username,
        "enabled": user.enabled,
        "admin": user.admin,
        "can_create": user.can_create or user.admin,
    }


def profile(actor):
    return {
        "id": actor.id,
        "username": actor.name,
        "admin": actor.admin,
        "can_create": actor.can_create,
        "approval_token_required": acl.requires_token(),
        "roles": actor.roles,
        "scope": acl.digest(actor.session)[:24],
    }


def log(db, actor, user, change, project=None):
    db.add(m.AccessChange(actor_id=actor.id, target_id=user.id, project_id=project, change=change))


def revoke(db, user):
    db.query(m.SiteSession).filter_by(user_id=user.id).delete(synchronize_session=False)


@router.post("/login")
def login(data: Login, request: Request, response: Response, db: DbSession):
    user = db.query(m.SiteUser).filter_by(username=data.username).first()
    now = acl.now()
    if user and user.retry_after and user.retry_after > now:
        raise HTTPException(429, "失败次数过多，请稍后再试")
    valid = verify(data.password.get_secret_value(), user.password_hash if user else None)
    if not valid or not user or not user.enabled:
        if user:
            user.failures += 1
            if user.failures >= 5:
                user.retry_after = now + timedelta(seconds=60)
                user.failures = 0
            db.commit()
        raise HTTPException(401, "用户名或密码不正确，或账号已停用")
    user.failures, user.retry_after = 0, None
    raw = secrets.token_urlsafe(32)
    previous = acl.digest(request.cookies.get(acl.COOKIE, ""))
    db.query(m.SiteSession).filter(
        (m.SiteSession.digest == previous) | (m.SiteSession.expires <= now)
    ).delete(synchronize_session=False)
    db.add(
        m.SiteSession(digest=acl.digest(raw), user_id=user.id, expires=now + timedelta(seconds=TTL))
    )
    db.commit()
    response.set_cookie(
        acl.COOKIE,
        raw,
        max_age=TTL,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/",
    )
    return profile(acl.identity(db, acl.digest(raw)))


@router.get("/me")
def me(request: Request, response: Response, db: DbSession):
    if not acl.local_mode():
        return profile(acl.principal(request, db))

    # The browser owns this workspace. Never reuse a team session or a shared admin.
    key = acl.session_key(request)
    session = db.get(m.SiteSession, key)
    if not session or session.expires <= acl.now():
        raw = secrets.token_urlsafe(32)
        key = acl.digest("local:" + raw)
        user = m.SiteUser(
            username="local-" + secrets.token_hex(12),
            password_hash=hash_password(secrets.token_urlsafe(32)),
            can_create=True,
            admin=False,
        )
        db.add(user)
        db.flush()
        lifetime = timedelta(days=365)
        db.add(m.SiteSession(digest=key, user_id=user.id, expires=acl.now() + lifetime))
        db.commit()
        response.set_cookie(
            acl.LOCAL_COOKIE,
            raw,
            max_age=int(lifetime.total_seconds()),
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
    actor = acl.identity(db, key)
    return {**profile(actor), "local": True, "username": "本机工作区"}


@router.post("/logout")
def logout(request: Request, response: Response, db: DbSession):
    db.query(m.SiteSession).filter_by(
        digest=acl.digest(request.cookies.get(acl.COOKIE, ""))
    ).delete()
    db.commit()
    response.delete_cookie(
        acl.COOKIE, path="/", httponly=True, samesite="strict", secure=request.url.scheme == "https"
    )
    return {"ok": True}


@router.post("/password")
def password(data: ChangePassword, actor: Current, db: DbSession, response: Response):
    user = db.get(m.SiteUser, actor.id)
    if not verify(data.previous.get_secret_value(), user.password_hash):
        raise HTTPException(403, "原密码不正确")
    user.password_hash = hash_password(data.password.get_secret_value())
    revoke(db, user)
    log(db, actor, user, "password_changed")
    db.commit()
    response.delete_cookie(acl.COOKIE, path="/")
    return {"ok": True}


@router.get("/users")
def users(actor: Current, db: DbSession):
    require_admin(actor)
    return [public(u) for u in db.query(m.SiteUser).order_by(m.SiteUser.id)]


@router.post("/users", status_code=201)
def create(data: NewUser, actor: Current, db: DbSession):
    require_admin(actor)
    user = m.SiteUser(
        username=data.username,
        can_create=data.can_create,
        password_hash=hash_password(data.password.get_secret_value()),
    )
    db.add(user)
    try:
        db.flush()
        log(db, actor, user, "created")
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "用户名已存在") from None
    return public(user)


@router.patch("/users/{uid}")
def update(uid: int, data: Update, actor: Current, db: DbSession):
    require_admin(actor)
    user = db.get(m.SiteUser, uid)
    if not user:
        raise HTTPException(404, "找不到用户")
    if user.admin:
        raise HTTPException(403, "管理员请使用本人修改密码入口")
    if data.password is not None:
        user.password_hash = hash_password(data.password.get_secret_value())
        user.failures, user.retry_after = 0, None
        revoke(db, user)
        # A reset may transfer the account. Do not transfer the previous holder's API access.
        db.query(m.PersonalModel).filter_by(user_id=user.id).delete(synchronize_session=False)
        log(db, actor, user, "password_reset")
    if data.enabled is not None:
        user.enabled = data.enabled
        if not data.enabled:
            revoke(db, user)
            suspend(db, user.id)
        log(db, actor, user, f"enabled={data.enabled}")
    if data.can_create is not None:
        user.can_create = data.can_create
        log(db, actor, user, f"create={data.can_create}")
    db.commit()
    return public(user)


def project(db, actor, pid):
    actor.check(pid, {"manager"})
    if not db.get(m.Project, pid):
        raise HTTPException(404, "项目不存在")


@router.get("/projects/{pid}/members")
def members(pid: int, actor: Current, db: DbSession):
    project(db, actor, pid)
    return [
        {"username": u.username, "role": r, "enabled": u.enabled}
        for u, r in db.query(m.SiteUser, m.ProjectMember.role)
        .join(m.ProjectMember)
        .filter(m.ProjectMember.project_id == pid)
        .order_by(m.SiteUser.id)
    ]


@router.post("/projects/{pid}/members")
def grant(pid: int, data: Grant, actor: Current, db: DbSession):
    project(db, actor, pid)
    user = db.query(m.SiteUser).filter_by(username=data.username).first()
    if not user or user.admin:
        raise HTTPException(404, "找不到可分配的普通账号")
    member = db.get(m.ProjectMember, (pid, user.id))
    if not actor.admin and (data.role == "manager" or member and member.role == "manager"):
        raise HTTPException(403, "仅站点管理员可调整项目管理员")
    if data.role == "remove":
        if not member:
            raise HTTPException(404, "成员不存在")
        db.delete(member)
    elif member:
        member.role = data.role
    else:
        db.add(m.ProjectMember(project_id=pid, user_id=user.id, role=data.role))
    if data.role not in acl.WRITE:
        suspend(db, user.id, pid)
    log(db, actor, user, data.role, pid)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "成员已有变更，请刷新") from None
    return members(pid, actor, db)


@router.get("/changes")
def changes(actor: Current, db: DbSession):
    require_admin(actor)
    return [
        {
            "at": x.at,
            "actor": db.get(m.SiteUser, x.actor_id).username,
            "target": db.get(m.SiteUser, x.target_id).username,
            "project_id": x.project_id,
            "change": x.change,
        }
        for x in db.query(m.AccessChange).order_by(m.AccessChange.id.desc()).limit(50)
    ]


if __name__ == "__main__":
    from apps.api.app.core.database import Base, SessionLocal, engine

    Base.metadata.create_all(bind=engine)
    with SessionLocal() as session:
        if session.query(m.SiteUser.id).first():
            raise SystemExit("站点已初始化，已有用户未变更")
        name = input("管理员账号（默认 admin） ").strip() or "admin"
        secret = getpass.getpass("设置登录密码（至少 12 位） ")
        if secret != getpass.getpass("再次输入密码 "):
            raise SystemExit("两次密码不一致")
        try:
            bootstrap(session, name, secret)
        except ValueError:
            raise SystemExit("用户名请使用字母、数字、中文或 . - _ ，最多 64 位") from None
        except HTTPException as exc:
            raise SystemExit(exc.detail) from None
        print("管理员已创建")
