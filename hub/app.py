"""Productivity Hub — a small portal that aggregates HTML tools behind role-based access control.

Run locally:
    pip install -r requirements.txt
    python app.py                      # http://localhost:5000

Production:
    gunicorn -w 2 -b 0.0.0.0:8000 app:app
"""
import functools
import os
import re
import secrets
import sqlite3
import sys
import uuid

import click
from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("HUB_DATA_DIR", os.path.join(BASE_DIR, "data"))
TOOLS_DIR = os.path.join(DATA_DIR, "tools")
DB_PATH = os.path.join(DATA_DIR, "hub.db")
ALLOWED_EXT = {".html", ".htm"}
DEFAULT_ROLES = [
    ("admin", "Full access: sees every tool and manages the hub", 1),
    ("manager", "Managers", 0),
    ("lead", "Team leads", 0),
    ("tester", "Testers", 0),
]
# Sandbox applied to tools marked "isolated": scripts run, but in an opaque origin,
# so a tool can't read hub data or act on the hub as the logged-in user.
SANDBOX = "allow-scripts allow-forms allow-popups allow-modals allow-downloads"

os.makedirs(TOOLS_DIR, exist_ok=True)


def _secret_key():
    if os.environ.get("HUB_SECRET_KEY"):
        return os.environ["HUB_SECRET_KEY"]
    path = os.path.join(DATA_DIR, "secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(path, 0o600)
    with open(path) as f:
        return f.read().strip()


app = Flask(__name__)
app.config.update(
    SECRET_KEY=_secret_key(),
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("HUB_SECURE_COOKIES", "0") == "1",
)


# ---------------------------------------------------------------- database

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def _close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS roles (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    is_admin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL COLLATE NOCASE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS user_roles (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role_id INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, role_id)
);
CREATE TABLE IF NOT EXISTS tools (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    isolated INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS tool_roles (
    tool_id INTEGER NOT NULL REFERENCES tools(id) ON DELETE CASCADE,
    role_id INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    PRIMARY KEY (tool_id, role_id)
);
"""


def init_db():
    with app.app_context():
        conn = db()
        conn.executescript(SCHEMA)
        if not conn.execute("SELECT 1 FROM roles").fetchone():
            conn.executemany("INSERT INTO roles (name, description, is_admin) VALUES (?, ?, ?)", DEFAULT_ROLES)
        if not conn.execute("SELECT 1 FROM users").fetchone():
            username = os.environ.get("HUB_ADMIN_USER", "admin")
            password = os.environ.get("HUB_ADMIN_PASSWORD") or secrets.token_urlsafe(12)
            cur = conn.execute("INSERT INTO users (username, display_name, password_hash) VALUES (?, ?, ?)",
                               (username, "Administrator", generate_password_hash(password)))
            admin_role = conn.execute("SELECT id FROM roles WHERE is_admin = 1 LIMIT 1").fetchone()
            conn.execute("INSERT INTO user_roles VALUES (?, ?)", (cur.lastrowid, admin_role["id"]))
            if not os.environ.get("HUB_ADMIN_PASSWORD"):
                print(f"\n*** Productivity Hub: created admin user '{username}' "
                      f"with password: {password}\n*** Change it after logging in.\n", file=sys.stderr)
        conn.commit()


def all_roles():
    return db().execute("SELECT * FROM roles ORDER BY is_admin DESC, name").fetchall()


def roles_of_user(user_id):
    return db().execute("SELECT r.* FROM roles r JOIN user_roles ur ON ur.role_id = r.id "
                        "WHERE ur.user_id = ? ORDER BY r.name", (user_id,)).fetchall()


def roles_of_tool(tool_id):
    return db().execute("SELECT r.* FROM roles r JOIN tool_roles tr ON tr.role_id = r.id "
                        "WHERE tr.tool_id = ? ORDER BY r.name", (tool_id,)).fetchall()


def active_admin_count(excluding_user=None):
    return db().execute(
        "SELECT COUNT(DISTINCT u.id) FROM users u JOIN user_roles ur ON ur.user_id = u.id "
        "JOIN roles r ON r.id = ur.role_id WHERE r.is_admin = 1 AND u.active = 1 AND u.id != ?",
        (excluding_user or -1,)).fetchone()[0]


# ---------------------------------------------------------------- auth & access

@app.before_request
def load_user():
    g.user, g.roles, g.is_admin = None, [], False
    uid = session.get("uid")
    if uid:
        user = db().execute("SELECT * FROM users WHERE id = ? AND active = 1", (uid,)).fetchone()
        if user is None:
            session.clear()
        else:
            g.user = user
            g.roles = roles_of_user(uid)
            g.is_admin = any(r["is_admin"] for r in g.roles)


@app.before_request
def csrf_protect():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    if request.method == "POST":
        if not secrets.compare_digest(request.form.get("csrf_token", ""), session["csrf"]):
            abort(400, "Invalid or missing CSRF token — reload the page and try again.")


@app.context_processor
def inject_globals():
    return {"csrf_token": session.get("csrf", ""), "user": g.user, "is_admin": g.is_admin,
            "my_roles": g.roles}


def login_required(view):
    @functools.wraps(view)
    def wrapped(*a, **kw):
        if g.user is None:
            return redirect(url_for("login", next=request.path))
        return view(*a, **kw)
    return wrapped


def admin_required(view):
    @functools.wraps(view)
    @login_required
    def wrapped(*a, **kw):
        if not g.is_admin:
            abort(403)
        return view(*a, **kw)
    return wrapped


def visible_tools():
    if g.is_admin:
        return db().execute("SELECT * FROM tools ORDER BY category, name").fetchall()
    return db().execute(
        "SELECT DISTINCT t.* FROM tools t JOIN tool_roles tr ON tr.tool_id = t.id "
        "JOIN user_roles ur ON ur.role_id = tr.role_id WHERE ur.user_id = ? "
        "ORDER BY t.category, t.name", (g.user["id"],)).fetchall()


def get_tool_or_403(tool_id):
    tool = db().execute("SELECT * FROM tools WHERE id = ?", (tool_id,)).fetchone()
    if tool is None:
        abort(404)
    if not g.is_admin:
        allowed = db().execute(
            "SELECT 1 FROM tool_roles tr JOIN user_roles ur ON ur.role_id = tr.role_id "
            "WHERE tr.tool_id = ? AND ur.user_id = ?", (tool_id, g.user["id"])).fetchone()
        if not allowed:
            abort(403)
    return tool


def _safe_next(target):
    return target if target and target.startswith("/") and not target.startswith("//") else url_for("index")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = db().execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if user and user["active"] and check_password_hash(user["password_hash"], password):
            csrf = session.get("csrf")
            session.clear()
            session["uid"] = user["id"]
            session["csrf"] = csrf or secrets.token_urlsafe(32)
            session.permanent = True
            return redirect(_safe_next(request.args.get("next")))
        flash("Wrong username or password.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    if request.method == "POST":
        current = request.form.get("current", "")
        new = request.form.get("new", "")
        if not check_password_hash(g.user["password_hash"], current):
            flash("Current password is incorrect.", "error")
        elif len(new) < 8:
            flash("New password must be at least 8 characters.", "error")
        elif new != request.form.get("confirm", ""):
            flash("New passwords don't match.", "error")
        else:
            db().execute("UPDATE users SET password_hash = ? WHERE id = ?",
                         (generate_password_hash(new), g.user["id"]))
            db().commit()
            flash("Password changed.", "ok")
            return redirect(url_for("account"))
    return render_template("account.html")


# ---------------------------------------------------------------- tools (viewer side)

@app.route("/")
@login_required
def index():
    tools = visible_tools()
    tool_roles = {t["id"]: roles_of_tool(t["id"]) for t in tools} if g.is_admin else {}
    categories = sorted({t["category"] for t in tools if t["category"]})
    return render_template("index.html", tools=tools, tool_roles=tool_roles, categories=categories)


@app.route("/t/<int:tool_id>")
@login_required
def tool_page(tool_id):
    tool = get_tool_or_403(tool_id)
    return render_template("tool.html", tool=tool, sandbox=SANDBOX)


@app.route("/t/<int:tool_id>/raw")
@login_required
def tool_raw(tool_id):
    tool = get_tool_or_403(tool_id)
    path = os.path.join(TOOLS_DIR, tool["filename"])
    if not os.path.isfile(path):
        abort(404, "The tool's file is missing on disk.")
    with open(path, "rb") as f:
        body = f.read()
    resp = Response(body, mimetype="text/html")
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if tool["isolated"]:
        resp.headers["Content-Security-Policy"] = f"sandbox {SANDBOX}"
    return resp


# ---------------------------------------------------------------- admin: tools

def _slug_category(value):
    return re.sub(r"\s+", " ", value or "").strip()[:60]


def _save_upload(file_storage):
    ext = os.path.splitext(file_storage.filename or "")[1].lower()
    if ext not in ALLOWED_EXT:
        raise ValueError("Only .html / .htm files can be uploaded.")
    name = f"{uuid.uuid4().hex}.html"
    file_storage.save(os.path.join(TOOLS_DIR, name))
    return name


def _remove_file(filename):
    path = os.path.join(TOOLS_DIR, filename)
    if os.path.isfile(path):
        os.remove(path)


def _set_tool_roles(tool_id, role_ids):
    db().execute("DELETE FROM tool_roles WHERE tool_id = ?", (tool_id,))
    db().executemany("INSERT INTO tool_roles VALUES (?, ?)", [(tool_id, int(r)) for r in role_ids])


@app.route("/admin/tools")
@admin_required
def admin_tools():
    tools = db().execute("SELECT * FROM tools ORDER BY category, name").fetchall()
    return render_template("admin_tools.html", tools=tools,
                           tool_roles={t["id"]: roles_of_tool(t["id"]) for t in tools})


@app.route("/admin/tools/new", methods=["GET", "POST"])
@app.route("/admin/tools/<int:tool_id>/edit", methods=["GET", "POST"])
@admin_required
def admin_tool_form(tool_id=None):
    tool = None
    if tool_id is not None:
        tool = db().execute("SELECT * FROM tools WHERE id = ?", (tool_id,)).fetchone() or abort(404)
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        upload = request.files.get("file")
        has_upload = upload is not None and upload.filename
        role_ids = request.form.getlist("roles")
        if not name and has_upload:
            name = os.path.splitext(os.path.basename(upload.filename))[0].replace("_", " ").replace("-", " ").title()
        try:
            if not name:
                raise ValueError("Give the tool a name.")
            if tool is None and not has_upload:
                raise ValueError("Choose an HTML file to upload.")
            fields = (name[:120], request.form.get("description", "").strip()[:500],
                      _slug_category(request.form.get("category")),
                      1 if request.form.get("isolated") else 0)
            new_file = _save_upload(upload) if has_upload else None
        except ValueError as e:
            flash(str(e), "error")
            return render_template("tool_form.html", tool=tool, roles=all_roles(),
                                   selected={int(r) for r in role_ids}, form=request.form)
        if tool is None:
            cur = db().execute("INSERT INTO tools (name, description, category, isolated, filename) "
                               "VALUES (?, ?, ?, ?, ?)", (*fields, new_file))
            tool_id = cur.lastrowid
            flash(f"Added “{name}”.", "ok")
        else:
            db().execute("UPDATE tools SET name = ?, description = ?, category = ?, isolated = ?, "
                         "updated_at = CURRENT_TIMESTAMP WHERE id = ?", (*fields, tool_id))
            if new_file:
                db().execute("UPDATE tools SET filename = ? WHERE id = ?", (new_file, tool_id))
                _remove_file(tool["filename"])
            flash(f"Saved “{name}”.", "ok")
        _set_tool_roles(tool_id, role_ids)
        db().commit()
        if not role_ids:
            flash("No roles selected — only admins can see this tool.", "warn")
        return redirect(url_for("admin_tools"))
    selected = {r["id"] for r in roles_of_tool(tool_id)} if tool else set()
    return render_template("tool_form.html", tool=tool, roles=all_roles(), selected=selected, form={})


@app.route("/admin/tools/<int:tool_id>/delete", methods=["POST"])
@admin_required
def admin_tool_delete(tool_id):
    tool = db().execute("SELECT * FROM tools WHERE id = ?", (tool_id,)).fetchone() or abort(404)
    db().execute("DELETE FROM tools WHERE id = ?", (tool_id,))
    db().commit()
    _remove_file(tool["filename"])
    flash(f"Removed “{tool['name']}”.", "ok")
    return redirect(url_for("admin_tools"))


# ---------------------------------------------------------------- admin: users

@app.route("/admin/users")
@admin_required
def admin_users():
    users = db().execute("SELECT * FROM users ORDER BY username").fetchall()
    return render_template("admin_users.html", users=users,
                           user_roles={u["id"]: roles_of_user(u["id"]) for u in users})


@app.route("/admin/users/new", methods=["GET", "POST"])
@app.route("/admin/users/<int:user_id>/edit", methods=["GET", "POST"])
@admin_required
def admin_user_form(user_id=None):
    target = None
    if user_id is not None:
        target = db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone() or abort(404)
    roles = all_roles()
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        display = request.form.get("display_name", "").strip()[:80]
        password = request.form.get("password", "")
        active = 1 if request.form.get("active") else 0
        role_ids = {int(r) for r in request.form.getlist("roles")}
        admin_ids = {r["id"] for r in roles if r["is_admin"]}
        error = None
        if not re.fullmatch(r"[A-Za-z0-9._@-]{2,64}", username):
            error = "Username: 2–64 characters, letters, digits and . _ @ - only."
        elif target is None and len(password) < 8:
            error = "Password must be at least 8 characters."
        elif password and len(password) < 8:
            error = "New password must be at least 8 characters."
        elif db().execute("SELECT 1 FROM users WHERE username = ? AND id != ?",
                          (username, user_id or -1)).fetchone():
            error = "That username is taken."
        elif target is not None and (not active or not (role_ids & admin_ids)) \
                and any(r["is_admin"] for r in roles_of_user(user_id)) and active_admin_count(user_id) == 0:
            error = "This is the last active admin — keep them active with an admin role."
        if error:
            flash(error, "error")
            return render_template("user_form.html", target=target, roles=roles, selected=role_ids, form=request.form)
        if target is None:
            cur = db().execute("INSERT INTO users (username, display_name, password_hash, active) VALUES (?, ?, ?, ?)",
                               (username, display, generate_password_hash(password), active))
            user_id = cur.lastrowid
        else:
            db().execute("UPDATE users SET username = ?, display_name = ?, active = ? WHERE id = ?",
                         (username, display, active, user_id))
            if password:
                db().execute("UPDATE users SET password_hash = ? WHERE id = ?",
                             (generate_password_hash(password), user_id))
        db().execute("DELETE FROM user_roles WHERE user_id = ?", (user_id,))
        db().executemany("INSERT INTO user_roles VALUES (?, ?)", [(user_id, r) for r in role_ids])
        db().commit()
        flash(f"Saved user {username}.", "ok")
        return redirect(url_for("admin_users"))
    selected = {r["id"] for r in roles_of_user(user_id)} if target else set()
    return render_template("user_form.html", target=target, roles=roles, selected=selected, form={})


@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@admin_required
def admin_user_delete(user_id):
    target = db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone() or abort(404)
    if user_id == g.user["id"]:
        flash("You can't delete your own account.", "error")
    elif any(r["is_admin"] for r in roles_of_user(user_id)) and active_admin_count(user_id) == 0:
        flash("Can't delete the last active admin.", "error")
    else:
        db().execute("DELETE FROM users WHERE id = ?", (user_id,))
        db().commit()
        flash(f"Deleted user {target['username']}.", "ok")
    return redirect(url_for("admin_users"))


# ---------------------------------------------------------------- admin: roles

@app.route("/admin/roles", methods=["GET", "POST"])
@admin_required
def admin_roles():
    if request.method == "POST":
        name = request.form.get("name", "").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9 _-]{0,39}", name):
            flash("Role name: up to 40 lowercase letters, digits, spaces, _ or -.", "error")
        elif db().execute("SELECT 1 FROM roles WHERE name = ?", (name,)).fetchone():
            flash("That role already exists.", "error")
        else:
            db().execute("INSERT INTO roles (name, description) VALUES (?, ?)",
                         (name, request.form.get("description", "").strip()[:120]))
            db().commit()
            flash(f"Added role {name}.", "ok")
        return redirect(url_for("admin_roles"))
    counts = {r["id"]: (
        db().execute("SELECT COUNT(*) FROM user_roles WHERE role_id = ?", (r["id"],)).fetchone()[0],
        db().execute("SELECT COUNT(*) FROM tool_roles WHERE role_id = ?", (r["id"],)).fetchone()[0],
    ) for r in all_roles()}
    return render_template("admin_roles.html", roles=all_roles(), counts=counts)


@app.route("/admin/roles/<int:role_id>/delete", methods=["POST"])
@admin_required
def admin_role_delete(role_id):
    role = db().execute("SELECT * FROM roles WHERE id = ?", (role_id,)).fetchone() or abort(404)
    if role["is_admin"]:
        flash("The admin role can't be deleted.", "error")
    else:
        db().execute("DELETE FROM roles WHERE id = ?", (role_id,))
        db().commit()
        flash(f"Deleted role {role['name']}.", "ok")
    return redirect(url_for("admin_roles"))


@app.errorhandler(403)
def forbidden(_e):
    return render_template("error.html", code=403, message="You don't have access to this."), 403


@app.errorhandler(404)
def not_found(_e):
    return render_template("error.html", code=404, message="Nothing here."), 404


# ---------------------------------------------------------------- CLI helpers

@app.cli.command("import-tools")
@click.argument("directory", type=click.Path(exists=True, file_okay=False))
@click.option("--roles", default="", help="Comma-separated role names, e.g. tester,lead")
@click.option("--category", default="", help="Category to put the tools in")
def import_tools(directory, roles, category):
    """Bulk-import every .html file in DIRECTORY."""
    names = [r.strip().lower() for r in roles.split(",") if r.strip()]
    role_rows = [db().execute("SELECT id FROM roles WHERE name = ?", (n,)).fetchone() for n in names]
    if None in role_rows:
        raise click.UsageError(f"Unknown role in: {roles}. Existing: {', '.join(r['name'] for r in all_roles())}")
    count = 0
    for entry in sorted(os.listdir(directory)):
        if os.path.splitext(entry)[1].lower() not in ALLOWED_EXT:
            continue
        stored = f"{uuid.uuid4().hex}.html"
        with open(os.path.join(directory, entry), "rb") as src, open(os.path.join(TOOLS_DIR, stored), "wb") as dst:
            dst.write(src.read())
        title = os.path.splitext(entry)[0].replace("_", " ").replace("-", " ").title()
        cur = db().execute("INSERT INTO tools (name, category, filename) VALUES (?, ?, ?)",
                           (title, _slug_category(category), stored))
        _set_tool_roles(cur.lastrowid, [r["id"] for r in role_rows])
        count += 1
        click.echo(f"  + {title}")
    db().commit()
    click.echo(f"Imported {count} tool(s).")


@app.cli.command("reset-password")
@click.argument("username")
@click.password_option()
def reset_password(username, password):
    """Set a user's password from the command line (e.g. if you're locked out)."""
    cur = db().execute("UPDATE users SET password_hash = ?, active = 1 WHERE username = ?",
                       (generate_password_hash(password), username))
    db().commit()
    click.echo("Password updated." if cur.rowcount else f"No user named {username}.")


init_db()

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)),
            debug=os.environ.get("FLASK_DEBUG") == "1")
