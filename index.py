from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Depends, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import List, Dict, Optional
import json
import uuid
import database
import auth
import time

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory session tracking for active users
# user_id -> {role, alias, real_name, icon, slot, websocket}
active_connections: Dict[str, Dict] = {}

class LoginRequest(BaseModel):
    role: str
    password: Optional[str] = None
    real_name: Optional[str] = None
    code: Optional[str] = None
    slot: Optional[int] = None

class LinkCreate(BaseModel):
    title: str
    url: str
    description: Optional[str] = None

class AnnouncementCreate(BaseModel):
    content: str

# --- API Routes ---

@app.post("/api/login")
async def login(req: LoginRequest):
    conn = database.get_db_connection()
    user_id = str(uuid.uuid4())
    token_data = {"id": user_id, "role": req.role}
    
    if req.role == "Admin":
        if not req.password or not req.slot:
            raise HTTPException(status_code=400, detail="Password and Slot required")
        
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = 'admin_password'")
        row = cursor.fetchone()
        
        # In a real app we'd use hashing, but for this shared changeable password
        # we check the stored value. The prompt says "share a single password".
        if req.password != row["value"]:
            raise HTTPException(status_code=401, detail="Invalid password")
        
        token_data["slot"] = req.slot
        token_data["real_name"] = f"Admin {req.slot}"
        
    elif req.role == "User":
        if not req.real_name or not req.code:
            raise HTTPException(status_code=400, detail="Name and Code required")
        
        if req.code == "sugar":
            token_data["role"] = "Standard User"
            token_data["alias"] = auth.generate_alias()
            token_data["real_name"] = req.real_name
        elif req.code == "gumnaam":
            token_data["role"] = "Agent"
            token_data["real_name"] = req.real_name
            token_data["icon"] = "🕵️" # Special agent icon
        else:
            raise HTTPException(status_code=401, detail="Invalid confirmation code")
            
    token = auth.create_access_token(token_data)
    conn.close()
    return {"access_token": token, "token_type": "bearer", "user": token_data}

@app.get("/api/links")
async def get_links():
    conn = database.get_db_connection()
    links = conn.execute("SELECT * FROM links").fetchall()
    conn.close()
    return [dict(l) for l in links]

@app.post("/api/links")
async def create_link(link: LinkCreate):
    # Auth check would go here (Admin only)
    conn = database.get_db_connection()
    conn.execute("INSERT INTO links (title, url, description) VALUES (?, ?, ?)",
                 (link.title, link.url, link.description))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.get("/api/announcements")
async def get_announcements():
    conn = database.get_db_connection()
    ann = conn.execute("SELECT * FROM announcements ORDER BY created_at DESC").fetchall()
    conn.close()
    return [dict(a) for a in ann]

@app.post("/api/announcements")
async def create_announcement(ann: AnnouncementCreate):
    conn = database.get_db_connection()
    conn.execute("INSERT INTO announcements (content) VALUES (?)", (ann.content,))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.get("/api/admins/status")
async def get_admin_status():
    conn = database.get_db_connection()
    status = conn.execute("SELECT slot, is_available FROM admin_status").fetchall()
    conn.close()
    return [dict(s) for s in status]

@app.post("/api/admins/toggle")
async def toggle_admin_status(slot: int, available: bool):
    conn = database.get_db_connection()
    conn.execute("UPDATE admin_status SET is_available = ? WHERE slot = ?", (available, slot))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.post("/api/admins/change-password")
async def change_admin_password(new_password: str):
    conn = database.get_db_connection()
    conn.execute("UPDATE settings SET value = ? WHERE key = 'admin_password'", (new_password,))
    conn.commit()
    conn.close()
    return {"status": "success"}

class MessageCreate(BaseModel):
    portal: str
    content: str
    target_id: Optional[str] = None

@app.post("/api/messages")
async def post_message(msg: MessageCreate, token: str):
    payload = auth.verify_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid token")
        
    sender_name = payload.get("real_name")
    
    # Masking logic similar to WS broadcast
    if msg.portal == "2":
        if payload["role"] != "Admin":
            sender_name = payload.get("real_name") # For portal 2, user sends real name to admin
    elif msg.portal == "3":
        if payload["role"] != "Admin":
            sender_name = payload.get("alias") or payload.get("real_name")
            
    # Note: real_name vs alias logic is usually handled on read to ensure proper masking per-recipient.
    # To keep this serverless rewrite simple, we store sender as the User ID or their actual visible credential, 
    # but since different people see it differently, we should store raw identity and filter on GET.
    
    conn = database.get_db_connection()
    conn.execute("INSERT INTO messages (portal, sender, icon, content, target_id) VALUES (?, ?, ?, ?, ?)",
                 (msg.portal, json.dumps(payload), payload.get("icon"), msg.content, msg.target_id))
    conn.commit()
    conn.close()
    return {"status": "success"}


@app.get("/api/messages")
async def get_messages(portal: str, token: str):
    payload = auth.verify_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid token")
        
    user_id = payload["id"]
    user_role = payload["role"]
    
    conn = database.get_db_connection()
    # Fetch recent messages for portal
    rows = conn.execute("SELECT * FROM messages WHERE portal = ? ORDER BY id ASC", (portal,)).fetchall()
    conn.close()
    
    visible_messages = []
    
    for row in rows:
        msg = dict(row)
        sender_data = json.loads(msg["sender"])
        can_see = False
        visible_sender_name = sender_data.get("real_name")
        
        if portal == "1":
            if user_role == "Admin" and sender_data["role"] == "Admin":
                can_see = True
                
        elif portal == "2":
            target_id = msg.get("target_id")
            sender_id = sender_data["id"]
            if (user_id == target_id or user_id == sender_id or user_role == "Admin"):
                can_see = True
                if user_role != "Admin" and sender_data["role"] == "Admin":
                    visible_sender_name = f"Admin {sender_data.get('slot')}"
                    
        elif portal == "3":
            if user_role in ["Admin", "Standard User"]:
                can_see = True
                if user_role != "Admin":
                    visible_sender_name = sender_data.get("alias") or sender_data.get("real_name")
                    
        elif portal == "4":
            if user_role in ["Admin", "Agent"] and sender_data["role"] in ["Admin", "Agent"]:
                can_see = True

        if can_see:
            visible_messages.append({
                "id": msg["id"],
                "portal": portal,
                "sender": visible_sender_name,
                "icon": msg["icon"],
                "content": msg["content"],
                "timestamp": msg["created_at"]
            })
            
    return visible_messages

# Vercel handles static files automatically.

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
