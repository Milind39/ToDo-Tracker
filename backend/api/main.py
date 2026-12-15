from fastapi import FastAPI, WebSocket, Request, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from supabase import create_client
import uvicorn
import os
import re
import subprocess
import asyncio
from pathlib import Path
from datetime import datetime

load_dotenv()

ALLOWED_ORIGINS = [
    o.strip() for o in os.getenv("ALLOWED_ORIGINS", "http://localhost:3000").split(",") if o.strip()
]
BASE_DIR = Path(__file__).resolve().parent

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

supabase = create_client(
    os.getenv("SUPABASE_URL") or os.getenv("NEXT_PUBLIC_SUPABASE_URL"),
    os.getenv("SUPABASE_ANON_KEY") or os.getenv("NEXT_PUBLIC_SUPABASE_ANON_KEY"),
)


def verify_bearer_token(token: str):
    if not token:
        raise HTTPException(status_code=401, detail="Missing authentication token")
    try:
        res = supabase.auth.get_user(token)
        if not res or not res.user:
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        return res.user
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Authentication failed")


def get_current_user(request: Request):
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    return verify_bearer_token(auth_header[7:].strip())


def assert_task_owner(task_id: int, user_id: str):
    res = supabase.table("tasks").select("id, user_id").eq("id", task_id).maybe_single().execute()
    if not res.data or res.data.get("user_id") != user_id:
        raise HTTPException(status_code=403, detail="Forbidden: task does not belong to user")


@app.post("/tracker-installed")
def tracker_installed(user=Depends(get_current_user)):
    supabase.table("profiles").update({"tracker_installed": True}).eq("id", user.id).execute()
    return {"status": "ok"}


@app.post("/start-tracker")
async def start_tracker(request: Request, user=Depends(get_current_user)):
    data = await request.json()
    app_name = str(data.get("appname") or "").strip()
    raw_task_id = data.get("task_id")
    try:
        task_id = int(raw_task_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid task_id")
    if not app_name or len(app_name) > 100 or not re.fullmatch(r"[A-Za-z0-9 ._()-]+", app_name):
        raise HTTPException(status_code=400, detail="Invalid appname")

    assert_task_owner(task_id, user.id)
    tracker_script = BASE_DIR.parent / "tracker" / "tracker.py"
    subprocess.Popen(["python", str(tracker_script), str(task_id), app_name])
    return {"message": f"Started tracking {app_name} for task {task_id}"}


@app.post("/stop-tracker")
async def stop_tracker(request: Request, user=Depends(get_current_user)):
    data = await request.json()
    raw_task_id = data.get("task_id")
    try:
        task_id = int(raw_task_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid task_id")

    assert_task_owner(task_id, user.id)
    flag_path = (BASE_DIR / f"stop_{task_id}.flag").resolve()
    if flag_path.parent != BASE_DIR:
        raise HTTPException(status_code=400, detail="Invalid flag path")
    with open(flag_path, "w") as f:
        f.write("stop")
    return {"message": f"Stop flag written for task {task_id}"}


@app.post("/update-usage")
async def update_usage(request: Request, user=Depends(get_current_user)):
    data = await request.json()
    try:
        task_id = int(data.get("task_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid task_id")
    app_name = str(data.get("app_name") or "").strip()[:100]
    seconds = int(data.get("seconds", 60))

    assert_task_owner(task_id, user.id)
    now = datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H:%M:%S")

    result = supabase.table("screen_time").select("id, duration_minutes").eq("task_id", task_id).maybe_single().execute()

    if result.data:
        screen_time_id = result.data["id"]
        minutes_list = result.data.get("duration_minutes") or []
        found = False
        for entry in minutes_list:
            if entry["date"] == date_str:
                entry["time"] = time_str
                entry["seconds"] += seconds
                found = True
                break
        if not found:
            minutes_list.append({"date": date_str, "time": time_str, "seconds": seconds})
        supabase.table("screen_time").update({
            "duration_minutes": minutes_list,
            "updated_at": now.strftime("%Y-%m-%d %H:%M:%S")
        }).eq("id", screen_time_id).execute()
    else:
        supabase.table("screen_time").insert({
            "task_id": task_id,
            "app_name": app_name,
            "date": date_str,
            "duration_minutes": [{
                "date": date_str,
                "time": time_str,
                "seconds": seconds
            }],
            "updated_at": now.strftime("%Y-%m-%d %H:%M:%S")
        }).execute()
    return {"message": f"Screen time updated for task {task_id}"}


@app.websocket("/ws/usage")
async def websocket_usage(websocket: WebSocket):
    token = websocket.query_params.get("token", "")
    auth_header = websocket.headers.get("Authorization", "")
    if not token and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    try:
        user = verify_bearer_token(token)
    except HTTPException:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    try:
        while True:
            result = supabase.table("screen_time") \
                .select("id, app_name, duration_minutes, updated_at, task_id, tasks!inner(is_active, user_id)") \
                .eq("tasks.is_active", True) \
                .eq("tasks.user_id", user.id) \
                .execute()
            await websocket.send_json(result.data)
            await asyncio.sleep(10)
    except Exception as e:
        print("WebSocket disconnected:", e)


@app.get("/screen-time")
async def get_screen_time(task_id: int, date: str, user=Depends(get_current_user)):
    assert_task_owner(task_id, user.id)
    result = supabase.table("screen_time").select("id, duration_minutes").eq("task_id", task_id).maybe_single().execute()
    if not result.data:
        return {"duration_minutes": []}
    today_logs = [log for log in result.data["duration_minutes"] if log["date"] == date]
    return {"duration_minutes": today_logs}


if __name__ == "__main__":
    uvicorn.run("main:app", host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")))
