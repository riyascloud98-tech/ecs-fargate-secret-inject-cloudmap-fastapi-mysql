import os
import time

from fastapi import FastAPI, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError

from .config import settings
from .db import Base, engine, get_db
from . import models
from .schemas import ItemCreate, ItemOut

app = FastAPI(title=settings.APP_NAME)

# Config keys sourced from Secrets Manager in ECS (via the "secrets" block
# of the task definition); everything else comes from Parameter Store /
# static task-def environment. Locally the same keys come from .env.
SECRET_KEYS = ["DB_USER", "DB_PASSWORD", "DB_NAME"]
PARAM_KEYS = ["DB_HOST", "DB_PORT", "APP_NAME"]


def _create_tables_with_retry(retries: int = 10, delay: float = 3.0):
    for attempt in range(1, retries + 1):
        try:
            Base.metadata.create_all(bind=engine)
            return
        except OperationalError:
            if attempt == retries:
                raise
            time.sleep(delay)


@app.on_event("startup")
def on_startup():
    _create_tables_with_retry()


@app.get("/health")
def health():
    return {"status": "ok", "app_env": settings.APP_ENV}


@app.get("/config-check")
def config_check():
    """Shows which config keys are present in os.environ without leaking
    secret values, so you can visually confirm whether they came from the
    local .env file or from ECS secret/parameter injection."""
    present_secrets = {k: bool(os.environ.get(k)) for k in SECRET_KEYS}
    present_params = {k: os.environ.get(k) for k in PARAM_KEYS}
    return {
        "app_env": settings.APP_ENV,
        "source": ".env file (local)" if settings.APP_ENV == "local" else "ECS injected env vars",
        "secrets_manager_keys_present": present_secrets,
        "parameter_store_values": present_params,
    }


@app.get("/db-check")
def db_check(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"db": "connected", "host": settings.DB_HOST}


@app.get("/items", response_model=list[ItemOut])
def list_items(db: Session = Depends(get_db)):
    return db.query(models.Item).all()


@app.post("/items", response_model=ItemOut)
def create_item(item: ItemCreate, db: Session = Depends(get_db)):
    db_item = models.Item(**item.model_dump())
    db.add(db_item)
    db.commit()
    db.refresh(db_item)
    return db_item


@app.get("/items/{item_id}", response_model=ItemOut)
def get_item(item_id: int, db: Session = Depends(get_db)):
    db_item = db.query(models.Item).filter(models.Item.id == item_id).first()
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    return db_item


@app.delete("/items/{item_id}")
def delete_item(item_id: int, db: Session = Depends(get_db)):
    db_item = db.query(models.Item).filter(models.Item.id == item_id).first()
    if not db_item:
        raise HTTPException(status_code=404, detail="Item not found")
    db.delete(db_item)
    db.commit()
    return {"deleted": item_id}
