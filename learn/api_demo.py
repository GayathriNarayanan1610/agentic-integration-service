import asyncio
from fastapi import FastAPI

app = FastAPI()

@app.get("/healthz")
async def healthz():
    return {"Status": "OK"}

@app.get("/slow")
async def slow():
    await asyncio.sleep(2)
    return {"done": True}