#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram 3-in-1 VIP Movie Multi-Bot + Flask backend.
Python 3.11+
Environment:
  BOT_TOKEN_1 (or BOT_TOKEN), BOT_TOKEN_2, BOT_TOKEN_3
  ADMIN_IDS (comma-separated) or ADMIN_ID
  DB_CHANNEL_ID, SLIP_ARCHIVE_CHANNEL_ID
  BASE_URL (or RENDER_EXTERNAL_URL), PORT (default 10000)
  KEEP_AWAKE_SECONDS (default 240)
  WEBAPP_BOT_TOKEN (optional; defaults to first configured token)
  FLASK_SECRET (optional; set a long random value in production)

Notes:
- Telegram Bot API does not provide a supported way to force arbitrary inline-button
  colors in all clients. Emoji labels are used for reliable visual status.
- Render Free web services may sleep despite self-pinging. A ping is health monitoring,
  not a guarantee against platform sleep.
- Local JSON is the working database. Channel backup uses a JSON document and stores
  its message/file IDs in the channel description when bot permissions allow it.
"""
from __future__ import annotations

import os, json, time, hmac, hashlib, threading, logging, tempfile, csv, io, re
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any
from urllib.parse import urljoin

import requests
import telebot
from telebot import types
from flask import Flask, request, jsonify, send_from_directory

# ----------------------------- Configuration -----------------------------
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(threadName)s %(message)s",
)
log = logging.getLogger("vip-multibot")
MMT = timezone(timedelta(hours=6, minutes=30))
DB_FILE = "kenbs_multi_db.json"
PORT = int(os.getenv("PORT", "10000"))
KEEP_AWAKE_SECONDS = max(60, int(os.getenv("KEEP_AWAKE_SECONDS", "240")))
BASE_URL = (os.getenv("BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
DB_CHANNEL_ID = os.getenv("DB_CHANNEL_ID", "").strip()
SLIP_ARCHIVE_CHANNEL_ID = os.getenv("SLIP_ARCHIVE_CHANNEL_ID", "").strip()
FLASK_SECRET = os.getenv("FLASK_SECRET", "change-this-secret-before-production")

def parse_ids(raw: str) -> set[int]:
    out = set()
    for item in (raw or "").split(","):
        item = item.strip()
        if item:
            try: out.add(int(item))
            except ValueError: log.warning("Ignoring invalid admin ID: %s", item)
    return out

ADMIN_IDS = parse_ids(os.getenv("ADMIN_IDS") or os.getenv("ADMIN_ID", ""))
TOKENS: dict[int, str] = {}
for i in range(1, 4):
    token = os.getenv(f"BOT_TOKEN_{i}", "").strip()
    if i == 1 and not token:
        token = os.getenv("BOT_TOKEN", "").strip()
    if token:
        TOKENS[i] = token
if not TOKENS:
    raise RuntimeError("Set BOT_TOKEN_1 (or BOT_TOKEN) at minimum.")

# ----------------------------- Database -----------------------------------
db_lock = threading.RLock()
order_lock = threading.RLock()
jr_lock = threading.RLock()
db: dict[str, Any] = {}

DEFAULT_PACKAGES = [
    {"id":"movie1","name":"🎬 1 Movie","price":1000,"kind":"single","open":True},
    {"id":"pack10","name":"🎬 10 Movies","price":5000,"kind":"full","count":10,"open":True},
    {"id":"pack20","name":"🎬 20 Movies","price":6000,"kind":"full","count":20,"open":True},
    {"id":"pack30","name":"🎬 30 Movies","price":8000,"kind":"full","count":30,"open":True},
    {"id":"special","name":"⭐ 1 Movie (အထူးကား)","price":2000,"kind":"special","open":True},
]
DEFAULT_UPGRADES = [
    {"id":"u10_20","name":"⬆️ Upgrade (10 → 20)","from":10,"to":20,"price":2000,"kind":"upgrade","open":True},
    {"id":"u10_30","name":"⬆️ Upgrade (10 → 30)","from":10,"to":30,"price":4000,"kind":"upgrade","open":True},
    {"id":"u20_30","name":"⬆️ Upgrade (20 → 30)","from":20,"to":30,"price":2000,"kind":"upgrade","open":True},
]
for a,b in [(10,40),(10,50),(20,40),(20,50),(30,40),(30,50),(40,50)]:
    DEFAULT_UPGRADES.append({"id":f"u{a}_{b}","name":f"⬆️ Upgrade ({a} → {b})","from":a,"to":b,
                             "price":0,"kind":"upgrade","open":False})
DEFAULT_DATA = {
    "version": 1, "bot_open": True, "bot_states": {},
    "poster_link":"https://t.me/+f6ZEADkKaZQwNmRl", "special_price":2000,
    "contacts":["@moon_translate25","@beststoryken"],
    "payments":[{"type":"KPay","number":"09764199664","name":"Min Zayar Oo"}],
