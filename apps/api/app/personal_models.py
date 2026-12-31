"""User-owned Chat Completions credentials, scoped independently from site providers."""

import ipaddress
import json
import math
import os
import re
import socket
from datetime import timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from cryptography.fernet import Fernet, InvalidToken
from pydantic import Field, SecretStr, field_validator, model_validator
from sqlalchemy import select

from apps.api.app import access
from apps.api.app import models as m
from packages.evaluation.archives import InvalidArchive, require
from packages.evaluation.skill_bundle import Strict

Record = m.PersonalModel


def vault():
    configured = os.environ.get("LOOPFORGE_MODEL_VAULT_KEY")
    if configured is not None:
        return Fernet(configured.encode("ascii"))
    # Same-user API + worker, including a separate worker after restart.
    directory = Path.home() / ".config" / "loopforge"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "model-vault.key"
    if (
        directory.is_symlink()
        or directory.stat().st_uid != os.getuid()
        or directory.stat().st_mode & 0o022
    ):
        raise ValueError("unsafe_key_directory")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as f:
            f.write(Fernet.generate_key())
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        info = os.fstat(f.fileno())
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("unsafe_key_file")
        return Fernet(f.read(128))


def public_ip(value):
    ip = ipaddress.ip_address(value)
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local:
        raise ValueError("not_public")
    if ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.is_site_local):
        raise ValueError("not_public")
    return str(ip)


def endpoint(raw):
    raw = raw.strip().rstrip("/")
    u = urlsplit(raw)
    host = u.hostname
    if (
        not raw.isascii()
        or not host
        or u.scheme != "https"
        or u.port == 0
        or not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?", u.netloc)
        or not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)*", u.path)
        or any(part in (".", "..") for part in u.path.split("/"))
        or u.geturl() != raw
        or "?" in raw
        or "#" in raw
        or host.endswith((".localhost", ".local", ".internal", ".home.arpa", "."))
        or "." not in host
    ):
        raise ValueError("invalid_endpoint")
    if re.fullmatch(r"[0-9.]+", host):
        public_ip(host)
    return raw if u.path.endswith("/chat/completions") else raw + "/chat/completions"


def exchange(url, secret, data=None, *, on_dispatch=None):
    """Pin a checked public address, retaining the original host for TLS and HTTP."""
    target = httpx.URL(url)
    host = target.raw_host.decode("ascii")
    records = socket.getaddrinfo(host, target.port or 443, type=socket.SOCK_STREAM)
    addresses = [public_ip(r[4][0]) for r in records]
    if not addresses:
        raise ValueError("no_route")
    headers = {
        "Host": target.netloc.decode("ascii"),
        "Authorization": "Bearer " + secret,
        "Accept-Encoding": "identity",
    }
    if on_dispatch is not None:
        on_dispatch(data["messages"][-1]["content"])
    with (
        httpx.Client(
            trust_env=False, follow_redirects=False, timeout=10 if data is None else 90
        ) as client,
        client.stream(
            "GET" if data is None else "POST",
            target.copy_with(host=addresses[0]),
            headers=headers,
            json=data,
            extensions={"sni_hostname": host},
        ) as response,
    ):
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise ValueError("upstream_rejected")
        raw = bytearray()
        for chunk in response.iter_bytes():
            if len(raw) + len(chunk) > 4 * 1024 * 1024:
                raise ValueError("response_too_large")
            raw.extend(chunk)
        return json.loads(raw)


class Options(Strict):
    label: str = Field(min_length=1, max_length=50)
    input_cny: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    output_cny: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    max_tokens: int = Field(default=1024, gt=0, le=65536)
    token_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"

    @model_validator(mode="after")
    def both_rates(self):
        if (self.input_cny is None) != (self.output_cny is None) or not self.label.strip():
            raise ValueError("check_label_and_prices")
        return self


class Add(Options):
    base_url: str = Field(max_length=512)
    api_key: SecretStr = Field(min_length=1, max_length=4096)
    models: list[str] = Field(min_length=1, max_length=32)
    save: bool = False

    @field_validator("base_url")
    @classmethod
    def normalize(cls, v):
        return endpoint(v)

    @model_validator(mode="after")
    def validate_secret(self):
        key = self.api_key.get_secret_value()
        if not re.fullmatch(r"[!-~]+", key) or len(set(self.models)) != len(self.models):
            raise ValueError("invalid_key_or_models")
        if any(not re.fullmatch(r"[A-Za-z0-9_./:@+-]{1,120}", name) for name in self.models):
            raise ValueError("invalid_model_name")
        if len(key) >= 8 and any(
            key in field for field in [self.base_url, self.label, *self.models]
        ):
            raise ValueError("secret_in_metadata")
        return self


def estimate(prompt, completion, input_cny, output_cny):
    if input_cny is None or output_cny is None:
        return None
    return math.ceil(prompt * input_cny + completion * output_cny)


class Personal(Options):
    id: str = Field(pattern=r"^me\.[a-f0-9]{32}$")
    model: str
    endpoint: str
    scope: Literal["personal", "temporary"]

    def public(self):
        return {**self.model_dump(), "ready": True}

    def check_request(self, original):
        # Only identity, retention and price metadata can change on renewal.
        settings = self.model_dump(exclude={"id", "label", "scope", "input_cny", "output_cny"})
        require(all(v == original.get(k) for k, v in settings.items()), "provider_changed")

    def price(self, prompt, completion):
        # No priced reservation for unknown rates. Reports retain the distinction.
        return estimate(prompt, completion, self.input_cny, self.output_cny) or 0


def create(db, owner, data, *, source=None):
    cipher = vault()
    result = []
    for name in data.models:
        api = Personal(
            **data.model_dump(exclude={"base_url", "api_key", "models", "save"}),
            id="me." + uuid4().hex,
            model=name,
            endpoint=data.base_url,
            scope="personal" if data.save else "temporary",
        )
        config = api.model_dump()
        blob = json.dumps(
            [owner, config, data.api_key.get_secret_value()], allow_nan=False
        ).encode()
        db.add(
            Record(
                id=api.id,
                user_id=owner,
                config=config,
                encrypted=cipher.encrypt(blob).decode(),
                expires=None if data.save else access.now() + timedelta(hours=1),
            )
        )
        if source:
            ctx = source.snapshot["context"]
            require(
                ctx.get("owner") == owner and not data.save and len(data.models) == 1,
                "credential_unavailable",
            )
            api.check_request(ctx["api"])
            db.flush()
            db.add(m.IterationGrant(model_id=api.id, source_run_id=source.run_id))
        result.append(api.public())
    db.commit()
    return result


def available(db, owner, *, source_run_id=None):
    q = db.query(Record).filter_by(user_id=owner, plan_id=None)
    grants = select(m.IterationGrant.model_id)
    if source_run_id is None:
        q = q.filter(~Record.id.in_(grants))
    else:
        pending = grants.filter_by(source_run_id=source_run_id, run_id=None)
        q = q.filter(Record.expires.is_(None) | Record.id.in_(pending))
    return {
        r.id: Personal.model_validate(r.config)
        for r in q
        if r.expires is None or r.expires > access.now()
    }


def unlock(db, owner, api, plan_id=None, *, source_run_id=None, iteration=None):
    r = db.get(Record, api.id)
    require(
        r
        and r.user_id == owner
        and r.config == api.model_dump()
        and (r.expires is None or r.expires > access.now())
        and (r.plan_id is None if api.scope == "personal" else r.plan_id == plan_id),
        "credential_unavailable",
    )
    if api.scope == "temporary":
        claim = db.get(m.IterationGrant, api.id)
        if iteration is not None:
            run = db.get(m.Run, claim.run_id) if claim and claim.run_id else None
            require(
                run
                and run.task.project_id == iteration["project_id"]
                and claim.source_run_id == iteration["source_run_id"]
                and run.run_config.get("business_iteration") == iteration,
                "credential_unavailable",
            )
        elif source_run_id is not None:
            require(
                claim and claim.source_run_id == source_run_id and claim.run_id is None,
                "credential_unavailable",
            )
        else:
            require(not claim, "credential_unavailable")
    try:
        uid, config, key = json.loads(vault().decrypt(r.encrypted.encode()))
    except (OSError, ValueError, InvalidToken):
        raise InvalidArchive("credential_unavailable") from None
    require(uid == owner and config == r.config, "credential_unavailable")
    return key


def bind(db, owner, api, job):
    source = (
        job.run_config["business_iteration"]["source_run_id"] if isinstance(job, m.Run) else None
    )
    unlock(db, owner, api, source_run_id=source)
    if api.scope == "temporary":
        # Claim in the same transaction as the run and its holdout reservation.
        changes = {"expires": access.now() + timedelta(hours=24)}
        if source is None:
            changes["plan_id"] = job.id
        else:
            claimed = (
                db.query(m.IterationGrant)
                .filter_by(model_id=api.id, source_run_id=source, run_id=None)
                .update({"run_id": job.id}, synchronize_session=False)
            )
            require(claimed == 1, "credential_unavailable")
        updated = (
            db.query(Record)
            .filter_by(id=api.id, user_id=owner, plan_id=None)
            .filter(Record.expires > access.now())
            .update(changes, synchronize_session=False)
        )
        require(updated == 1, "credential_unavailable")


def release(db, job):
    if job.snapshot["context"].get("api", {}).get("scope") == "temporary":
        db.query(Record).filter_by(plan_id=job.id).delete(synchronize_session=False)


def release_iteration(db, run_id):
    claim = db.query(m.IterationGrant).filter_by(run_id=run_id)
    model_id = claim.with_entities(m.IterationGrant.model_id).scalar()
    if model_id:
        claim.delete(synchronize_session=False)
        db.query(Record).filter_by(id=model_id).delete(synchronize_session=False)


def purge(db):
    removed = (
        db.query(Record).filter(Record.expires <= access.now()).delete(synchronize_session=False)
    )
    # SQLite deployments without FK enforcement do not cascade revocation.
    db.query(m.IterationGrant).filter(~m.IterationGrant.model_id.in_(select(Record.id))).delete(
        synchronize_session=False
    )
    return removed
