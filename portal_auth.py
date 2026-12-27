"""Developer-managed room allowlist. Passwords are salted hashes, never stored in plaintext.

Edit portal_rooms.json to enable/disable/delete existing rooms, or use the command
line registration tool to create or change a password.
"""
import argparse
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

DEFAULT_FILE = Path(__file__).with_name("portal_rooms.json")
ITERATIONS = 600_000
ROOM_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")

def registry_path():
    return Path(os.environ.get("GEOADJUST_PORTAL_ROOMS_FILE", str(DEFAULT_FILE)))

def load_registry(path=None):
    """Raise on invalid config. Do not register credentials from login entries."""
    path = Path(path) if path is not None else registry_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("rooms"), dict):
        raise ValueError("Expected a JSON object containing a rooms object.")
    rooms = data["rooms"]
    for room, entry in rooms.items():
        if not ROOM_PATTERN.fullmatch(room) or not isinstance(entry, dict):
            raise ValueError("Invalid room record.")
        if type(entry.get("enabled")) is not bool:
            raise ValueError("Room enabled flag must be true or false.")
        salt, digest = bytes.fromhex(entry["salt"]), bytes.fromhex(entry["password_hash"])
        if len(salt) != 16 or len(digest) != 32 or entry.get("iterations") != ITERATIONS or len(bytes.fromhex(entry["generation"])) != 16:
            raise ValueError("Invalid password hash record.")
    return rooms

def make_room(password):
    if not isinstance(password, str) or not 8 <= len(password) <= 1024:
        raise ValueError("Password must have at least 8 characters (12+ recommended).")
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS)
    return {"enabled":True, "salt":salt.hex(), "password_hash":derived.hex(), "iterations":ITERATIONS, "generation":secrets.token_hex(16)}

def revision(entry):
    return hashlib.sha256((entry["salt"]+entry["password_hash"]+entry["generation"]).encode("ascii")).hexdigest()

def registered_revision(room, path=None):
    try:
        entry = load_registry(path).get(room)
        return revision(entry) if entry and entry["enabled"] else None
    except (OSError, ValueError, TypeError, KeyError):
        return None  # fail closed if config is missing/corrupt

def authenticate_room(room, password, path=None):
    """Return an opaque credential revision on success; None for all failures."""
    if not isinstance(room,str) or not ROOM_PATTERN.fullmatch(room) or not isinstance(password,str) or len(password)>1024:
        return None
    try:
        entry = load_registry(path).get(room)
        if not entry or not entry["enabled"]:
            return None
        supplied = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(entry["salt"]), entry["iterations"])
        return revision(entry) if hmac.compare_digest(supplied, bytes.fromhex(entry["password_hash"])) else None
    except (OSError, ValueError, TypeError, KeyError):
        return None

def session_authorized(auth):
    room = auth.get("room_id", "")
    saved = auth.get("credential_revision")
    configured = registered_revision(room)
    return bool(saved and configured and hmac.compare_digest(saved, configured))

def write_registry(rooms, path=None):
    path = Path(path) if path is not None else registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic update protects logins against partly written JSON.
    fd, temp = tempfile.mkstemp(prefix=".portal_rooms_", dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump({"rooms":rooms},f,indent=2,sort_keys=True)
            f.write("\n")
        os.replace(temp,path)
    finally:
        if os.path.exists(temp): os.unlink(temp)

def cli():
    parser=argparse.ArgumentParser(description="Manage GEOADJUST registered rooms")
    parser.add_argument("command", choices=["register","disable","enable","remove","list"])
    parser.add_argument("room", nargs="?")
    args=parser.parse_args()
    path=registry_path()
    # Missing config can be created only by the developer CLI.
    rooms=load_registry(path) if path.exists() else {}
    if args.command=="list":
        for name, entry in sorted(rooms.items()):
            print(f"{name}: {'enabled' if entry['enabled'] else 'disabled'}")
        if not rooms: print("No registered rooms.")
        return
    if not args.room or not ROOM_PATTERN.fullmatch(args.room):
        parser.error("Room ID must be 1-64 letters, digits, periods, underscores or hyphens.")
    if args.command=="register":
        if args.room in rooms and input("Replace existing password and revoke its sessions? [y/N] ").lower()!="y":
            return
        password=getpass.getpass("New room password: ")
        if password != getpass.getpass("Confirm password: "):
            parser.error("Passwords do not match.")
        rooms[args.room]=make_room(password)
    else:
        if args.room not in rooms: parser.error("Room not registered.")
        if args.command=="remove": del rooms[args.room]
        else:
            # Preserve password but revoke existing sessions on status changes.
            rooms[args.room]["enabled"]=args.command=="enable"
            rooms[args.room]["generation"]=secrets.token_hex(16)
            if args.command=="enable":
                print("Enabled. Existing password is unchanged.")
    write_registry(rooms,path)
    print(f"Updated room {args.room} in {path.name}.")

if __name__=="__main__":
    cli()
