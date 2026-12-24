"""Admin-only user management. The admin role is enforced by auth.require_login."""
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

import auth
from database import user_store

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")
PAGE = Path(__file__).resolve().parent / "templates" / "admin.html"


class NewUser(BaseModel):
    username: str
    password: str
    role: str


class RoleChange(BaseModel):
    role: str


def _check_role(role):
    if role not in user_store.ROLES:
        raise HTTPException(422, f"Role must be one of: {', '.join(user_store.ROLES)}.")


def _need_admin(accounts: dict):
    """Refuse any change that would leave nobody able to manage users."""
    roles = {name: role for name, (_, role) in auth.env_users().items()}
    roles.update({name: role for name, (_, role) in accounts.items()})
    if "admin" not in roles.values():
        raise HTTPException(409, "At least one admin is needed. Add another admin first.")


def _database(action):
    try:
        return action()
    except SQLAlchemyError as error:
        logger.error("User management failed (%s)", type(error).__name__)
        raise HTTPException(503, "Could not reach the user table. Check that the DATABASE_URL "
                                 "role may create the datamind_auth schema.")


@router.get("")
def page():
    return FileResponse(str(PAGE))


@router.get("/users")
def list_users():
    accounts = _database(user_store.store.list)
    users = [{"username": n, "role": r, "source": "database"} for n, (_, r) in accounts.items()]
    users += [{"username": n, "role": r, "source": "DATAMIND_USERS"}
              for n, (_, r) in auth.env_users().items() if n not in accounts]
    return {"users": sorted(users, key=lambda u: u["username"].lower()), "roles": list(user_store.ROLES)}


@router.post("/users", status_code=201)
def add_user(new: NewUser):
    if not user_store.USERNAME.fullmatch(new.username):
        raise HTTPException(422, "Username: 1-64 letters, digits, dot, dash or underscore.")
    if not user_store.MIN_PASSWORD <= len(new.password) <= user_store.MAX_PASSWORD:
        raise HTTPException(422, f"Password must be {user_store.MIN_PASSWORD} to "
                                 f"{user_store.MAX_PASSWORD} characters.")
    _check_role(new.role)
    hashed = user_store.hash_password(new.password)

    def run():
        with user_store.store.change() as accounts:
            current = accounts.all()
            if new.username in current or new.username in auth.env_users():
                raise HTTPException(409, "That username is already taken.")
            _need_admin({**current, new.username: (hashed, new.role)})
            accounts.add(new.username, hashed, new.role)
    _database(run)
    return {"username": new.username, "role": new.role}


def _edit(username, apply):
    def run():
        with user_store.store.change() as accounts:
            current = accounts.all()
            if username not in current:
                if username in auth.env_users():
                    raise HTTPException(409, "This user comes from DATAMIND_USERS. Edit that setting.")
                raise HTTPException(404, "User not found.")
            apply(accounts, current)
    _database(run)


@router.patch("/users/{username}")
def change_role(username: str, change: RoleChange):
    _check_role(change.role)

    def apply(accounts, current):
        _need_admin({**current, username: (current[username][0], change.role)})
        accounts.set_role(username, change.role)
    _edit(username, apply)
    return {"username": username, "role": change.role}


@router.delete("/users/{username}")
def remove_user(username: str):
    def apply(accounts, current):
        _need_admin({n: v for n, v in current.items() if n != username})
        accounts.remove(username)
    _edit(username, apply)
    return {"removed": username}
