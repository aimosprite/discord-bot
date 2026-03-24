"""
Discord Daily Summary Bot — powered by OpenAI

Reads all messages from the day across a Discord server's text channels
and posts an AI-generated summary to a designated channel.

Usage:
  1. Copy .env.example to .env and fill in your tokens
  2. pip install -r requirements.txt
  3. python bot.py
"""

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, Union

import aiohttp
import discord
from discord.ext import commands, tasks
from openai import OpenAI
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
SUMMARY_CHANNEL_NAME = os.getenv("SUMMARY_CHANNEL", "daily-summary")
SUMMARY_HOUR = int(os.getenv("SUMMARY_HOUR", "23"))  # 24h format, UTC
SUMMARY_MINUTE = int(os.getenv("SUMMARY_MINUTE", "55"))
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5.4")
MAX_TOKENS_PER_CHANNEL = int(os.getenv("MAX_TOKENS_PER_CHANNEL", "8000"))
IGNORED_CHANNELS = [
    c.strip()
    for c in os.getenv("IGNORED_CHANNELS", "").split(",")
    if c.strip()
]
DB_PATH = os.getenv("DB_PATH", "messages.db")
BACKFILL_DAYS = int(os.getenv("BACKFILL_DAYS", "30"))

# GitHub repo integration (optional)
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
# Comma-separated: owner/repo1,owner/repo2 (e.g. aimosprite/aimo,aimosprite/discord-bot)
GITHUB_REPOS = [
    r.strip() for r in os.getenv("GITHUB_REPO", "").split(",") if r.strip()
]
GITHUB_WEBHOOK_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET", "")
REPO_CONTEXT_FILES = [
    f.strip()
    for f in os.getenv("REPO_CONTEXT_FILES", "README.md,bot.py,requirements.txt").split(",")
    if f.strip()
]
REPO_CONTEXT_MAX_CHARS = int(os.getenv("REPO_CONTEXT_MAX_CHARS", "40000"))
INCLUDE_REPO_FOLDER_STRUCTURE = os.getenv("INCLUDE_REPO_FOLDER_STRUCTURE", "true").lower() in ("1", "true", "yes")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("summary-bot")

# ---------------------------------------------------------------------------
# Discord client setup
# ---------------------------------------------------------------------------
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)
openai_client = OpenAI(api_key=OPENAI_API_KEY)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FORMATTING_RULES = """\
Formatting (CRITICAL - follow exactly):
- Write in clean, flowing prose. No line breaks in the middle of sentences.
- Punctuation must be attached to the preceding word: "word." not "word ."
- Use at most ONE blank line between sections. Never use 3+ consecutive newlines.
- Use Discord markdown: **bold** for emphasis, `-` for bullet points.
- Do not put bold phrases on their own line when part of a sentence.
- No trailing spaces. No double spaces between words."""


def _clean_formatting(text: str) -> str:
    """Clean up common formatting artifacts from model responses."""
    if not text:
        return ""
    text = "\n".join(line.rstrip() for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r" +([.,;:!?])", r"\1", text)
    text = re.sub(
        r"\n+(\*{1,3}[^*\n]+\*{1,3})\n+([.,;:!?])",
        r" \1\2",
        text,
    )
    return text.strip()


def clean_discord_output(text: str) -> str:
    """Aggressive cleanup for all text sent to Discord. Run before split_and_send."""
    if not text:
        return ""
    # Strip each line and remove trailing spaces
    lines = [line.rstrip() for line in text.splitlines()]
    # Collapse 3+ newlines to 2
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Fix space before punctuation (common LLM mistake)
    text = re.sub(r" +([.,;:!?])", r"\1", text)
    # Fix space after opening paren/bracket
    text = re.sub(r"([(\[])\s+", r"\1", text)
    # Fix space before closing paren/bracket
    text = re.sub(r"\s+([)\]])", r"\1", text)
    # Collapse multiple spaces to single
    text = re.sub(r" {2,}", " ", text)
    # Fix bold on own line before punctuation: "\n**foo**\n." -> " **foo**."
    text = re.sub(
        r"\n+(\*{1,3}[^*\n]+\*{1,3})\s*\n+\s*([.,;:!?])",
        r" \1\2",
        text,
    )
    # Remove leading/trailing whitespace from whole text
    return text.strip()


def _extract_text(response) -> str:
    """Extract text from an OpenAI chat completion response."""
    msg = response.choices[0].message if response.choices else None
    if not msg or not msg.content:
        return ""
    return _clean_formatting(msg.content.strip())


def truncate_text(text: str, max_chars: int) -> str:
    """Truncate text to roughly max_chars, preserving complete messages."""
    if len(text) <= max_chars:
        return text
    # Cut at a message boundary (newline before a timestamp bracket)
    truncated = text[:max_chars]
    last_newline = truncated.rfind("\n[")
    if last_newline > max_chars // 2:
        truncated = truncated[:last_newline]
    return truncated + "\n... (truncated, earlier messages omitted)"


async def fetch_channel_messages(
    channel: discord.TextChannel,
    after: datetime,
    before: datetime,
) -> list[str]:
    """Fetch all messages from a channel within a time window."""
    messages = []
    try:
        async for msg in channel.history(after=after, before=before, limit=None, oldest_first=True):
            # Skip bot messages (including our own summaries)
            if msg.author.bot:
                continue

            timestamp = msg.created_at.strftime("%I:%M %p")
            author = msg.author.display_name
            content = msg.content or ""

            # Note attachments
            if msg.attachments:
                attachment_names = ", ".join(a.filename for a in msg.attachments)
                content += f"\n  [Attachments: {attachment_names}]"

            # Note embeds
            for embed in msg.embeds:
                if embed.title:
                    content += f"\n  [Embed: {embed.title}]"
                if embed.url:
                    content += f"\n  {embed.url}"

            # Note replies
            reply_prefix = ""
            if msg.reference and msg.reference.resolved:
                ref = msg.reference.resolved
                if isinstance(ref, discord.Message):
                    reply_prefix = f"(replying to {ref.author.display_name}) "

            if content.strip():
                msg_link = (
                    f"https://discord.com/channels/"
                    f"{msg.guild.id}/{msg.channel.id}/{msg.id}"
                )
                messages.append(
                    f"[{timestamp}] {author}: {reply_prefix}{content} "
                    f"(<{msg_link}>)"
                )

    except discord.Forbidden:
        log.warning(f"No permission to read #{channel.name}")
    except Exception as e:
        log.error(f"Error reading #{channel.name}: {e}")

    return messages


async def collect_all_messages(
    guild: discord.Guild,
    after: datetime,
    before: datetime,
) -> dict[str, str]:
    """Collect messages from all readable text channels in a guild."""
    channel_messages: dict[str, str] = {}

    for channel in guild.text_channels:
        if channel.name in IGNORED_CHANNELS:
            continue

        messages = await fetch_channel_messages(channel, after, before)
        if messages:
            text = "\n".join(messages)
            # Rough token estimate: 1 token ≈ 4 chars
            text = truncate_text(text, MAX_TOKENS_PER_CHANNEL * 4)
            channel_messages[channel.name] = text
            log.info(f"  #{channel.name}: {len(messages)} messages")

    return channel_messages


def build_prompt(
    channel_messages: dict[str, str],
    date_str: str,
    repo_context: str = "",
) -> str:
    """Build the Claude prompt from collected messages."""
    repo_section = f"\n\n=== REPOSITORY CODEBASE (for context) ===\n{repo_context}" if repo_context else ""
    prompt = f"""You summarize daily progress for a Discord server on {date_str}.

Rules:
- Focus ONLY on progress toward the final product: decisions made, work completed, blockers hit, next steps.
- Keep it short. Use 1-2 sentence paragraphs max. Use bullet points for lists of items.
- Skip casual/social chatter entirely.
- Attribute decisions and commitments to specific people.
- When referencing a specific message or conversation, always include its hyperlink (provided in the context as <https://discord.com/channels/...>).
- Do NOT include a "Key Open Questions" or "Unresolved" section.
- Keep the entire summary under 400 words.

{FORMATTING_RULES}

Here are today's messages:

"""
    for ch_name, msgs in channel_messages.items():
        prompt += f"=== #{ch_name} ===\n{msgs}\n\n"
    if repo_section:
        prompt += repo_section + "\n\n"
    prompt += "Write the daily progress summary now."
    return prompt


def generate_summary(
    channel_messages: dict[str, str],
    date_str: str,
    repo_context: str = "",
) -> str:
    """Call Claude to generate a summary."""
    prompt = build_prompt(channel_messages, date_str, repo_context)

    log.info(f"Sending {len(prompt)} chars to OpenAI ({OPENAI_MODEL})...")

    response = openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        max_completion_tokens=2048,
        messages=[{"role": "user", "content": prompt}],
    )

    return _extract_text(response)


def find_summary_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    """Find the channel to post summaries in."""
    for channel in guild.text_channels:
        if channel.name == SUMMARY_CHANNEL_NAME:
            return channel
    return None


async def get_or_create_thread(ctx: commands.Context, name: str) -> discord.abc.Messageable:
    """If already in a thread, return it. Otherwise create a new thread on the message."""
    if isinstance(ctx.channel, discord.Thread):
        return ctx.channel
    return await ctx.message.create_thread(name=name[:100])


async def split_and_send(target: discord.abc.Messageable, content: str):
    """Send a message, splitting if it exceeds Discord's 2000 char limit."""
    content = clean_discord_output(content)
    if len(content) <= 2000:
        await target.send(content)
        return

    chunks = []
    current = ""
    for paragraph in content.split("\n\n"):
        if len(current) + len(paragraph) + 2 > 1900:
            chunks.append(current.strip())
            current = ""
        current += paragraph + "\n\n"
    if current.strip():
        chunks.append(current.strip())

    for i, chunk in enumerate(chunks):
        await target.send(chunk)
        if i < len(chunks) - 1:
            await asyncio.sleep(0.5)


# ---------------------------------------------------------------------------
# Persistent message store (SQLite + FTS5)
# ---------------------------------------------------------------------------

_STOP_WORDS = frozenset({
    "what", "is", "the", "a", "an", "in", "on", "at", "to", "for", "of",
    "and", "or", "are", "was", "were", "how", "why", "when", "where", "who",
    "which", "that", "this", "with", "from", "by", "about", "do", "does",
    "did", "will", "would", "could", "should", "can", "has", "have", "had",
    "been", "being", "be", "it", "its", "they", "them", "their", "we", "our",
    "i", "my", "me", "you", "your", "not", "but", "if", "so", "just",
    "than", "then", "also", "into", "out", "up", "down",
})

_backfill_done: set[int] = set()


def _get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    """Create tables, FTS5 index, and sync triggers."""
    conn = _get_db()
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id TEXT PRIMARY KEY,
            guild_id TEXT NOT NULL,
            channel_id TEXT NOT NULL DEFAULT '',
            channel_name TEXT NOT NULL,
            author TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TEXT NOT NULL
        )
    """)
    try:
        c.execute("ALTER TABLE messages ADD COLUMN channel_id TEXT NOT NULL DEFAULT ''")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_messages_guild_time
        ON messages(guild_id, timestamp DESC)
    """)
    c.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            channel_name, author, content,
            content=messages, content_rowid=rowid
        )
    """)
    c.executescript("""
        CREATE TRIGGER IF NOT EXISTS fts_insert AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, channel_name, author, content)
            VALUES (new.rowid, new.channel_name, new.author, new.content);
        END;
        CREATE TRIGGER IF NOT EXISTS fts_delete AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, channel_name, author, content)
            VALUES ('delete', old.rowid, old.channel_name, old.author, old.content);
        END;
        CREATE TRIGGER IF NOT EXISTS fts_update AFTER UPDATE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, channel_name, author, content)
            VALUES ('delete', old.rowid, old.channel_name, old.author, old.content);
            INSERT INTO messages_fts(rowid, channel_name, author, content)
            VALUES (new.rowid, new.channel_name, new.author, new.content);
        END;
    """)

    # Backfill empty channel_id using other messages from the same channel
    patched = c.execute("""
        UPDATE messages SET channel_id = (
            SELECT m2.channel_id FROM messages m2
            WHERE m2.channel_name = messages.channel_name
              AND m2.guild_id = messages.guild_id
              AND m2.channel_id != ''
            LIMIT 1
        )
        WHERE channel_id = ''
          AND EXISTS (
            SELECT 1 FROM messages m2
            WHERE m2.channel_name = messages.channel_name
              AND m2.guild_id = messages.guild_id
              AND m2.channel_id != ''
        )
    """).rowcount
    if patched:
        log.info(f"Patched channel_id on {patched} older messages")

    msg_count = c.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    if msg_count > 0:
        fts_count = c.execute(
            "SELECT COUNT(*) FROM messages_fts").fetchone()[0]
        if fts_count == 0:
            log.info(f"Rebuilding FTS index for {msg_count} messages...")
            c.execute(
                "INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")

    conn.commit()
    conn.close()
    log.info(f"Message database ready ({DB_PATH})")


def store_message(msg_id: str, guild_id: str, channel_id: str,
                  channel_name: str, author: str, content: str,
                  timestamp: str):
    """Persist a single message; backfill channel_id on existing rows if empty."""
    conn = _get_db()
    try:
        conn.execute(
            "INSERT INTO messages "
            "(id, guild_id, channel_id, channel_name, author, content, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET channel_id = excluded.channel_id "
            "WHERE messages.channel_id = ''",
            (msg_id, guild_id, channel_id, channel_name, author, content, timestamp),
        )
        conn.commit()
    finally:
        conn.close()


def store_messages_batch(rows: list[tuple]):
    """Bulk-insert messages; backfill channel_id on existing rows if empty."""
    conn = _get_db()
    try:
        conn.executemany(
            "INSERT INTO messages "
            "(id, guild_id, channel_id, channel_name, author, content, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET channel_id = excluded.channel_id "
            "WHERE messages.channel_id = ''", rows
        )
        conn.commit()
    finally:
        conn.close()


def _build_fts_query(question: str) -> str:
    """Convert a natural-language question into an FTS5 OR-query."""
    cleaned = re.sub(r"[^\w\s]", " ", question)
    words = [w for w in cleaned.lower().split()
             if w not in _STOP_WORDS and len(w) > 1]
    if not words:
        words = [w for w in cleaned.lower().split() if len(w) > 1][:3]
    if not words:
        return ""
    return " OR ".join(f'"{w}"' for w in words[:10])


def search_messages(guild_id: str, question: str,
                    limit: int = 80) -> list[dict]:
    """Full-text search for messages relevant to *question*."""
    fts_q = _build_fts_query(question)
    if not fts_q:
        return []
    conn = _get_db()
    try:
        rows = conn.execute("""
            SELECT m.id, m.guild_id, m.channel_id,
                   m.channel_name, m.author, m.content, m.timestamp
            FROM messages m
            JOIN messages_fts ON messages_fts.rowid = m.rowid
            WHERE messages_fts MATCH ? AND m.guild_id = ?
            ORDER BY rank
            LIMIT ?
        """, (fts_q, guild_id, limit)).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        log.error(f"FTS search failed: {e}")
        return []
    finally:
        conn.close()


def get_recent_messages(guild_id: str, days: int = 7,
                        limit: int = 500) -> list[dict]:
    """Return the most recent messages from the last *days* days."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = _get_db()
    try:
        rows = conn.execute("""
            SELECT id, guild_id, channel_id,
                   channel_name, author, content, timestamp
            FROM messages
            WHERE guild_id = ? AND timestamp >= ?
            ORDER BY timestamp DESC
            LIMIT ?
        """, (guild_id, cutoff, limit)).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        log.error(f"Recent-messages query failed: {e}")
        return []
    finally:
        conn.close()


def _format_db_messages(rows: list[dict], header: str,
                        max_chars: int = 60000) -> str:
    """Format DB rows into a readable context block for Claude."""
    if not rows:
        return ""
    by_channel: dict[str, list[str]] = {}
    for r in rows:
        ch = r["channel_name"]
        if ch not in by_channel:
            by_channel[ch] = []
        try:
            ts = datetime.fromisoformat(
                r["timestamp"]).strftime("%Y-%m-%d %I:%M %p")
        except (ValueError, TypeError):
            ts = r["timestamp"]
        msg_link = ""
        if r.get("channel_id") and r.get("id") and r.get("guild_id"):
            msg_link = (
                f" (<https://discord.com/channels/"
                f"{r['guild_id']}/{r['channel_id']}/{r['id']}>)"
            )
        by_channel[ch].append(
            f"[{ts}] {r['author']}: {r['content']}{msg_link}"
        )

    parts = [f"=== {header} ==="]
    for ch, msgs in by_channel.items():
        parts.append(f"\n## #{ch}")
        parts.extend(msgs)
    text = "\n".join(parts)
    return truncate_text(text, max_chars)


async def backfill_messages(guild: discord.Guild):
    """One-time backfill of message history from all readable channels."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=BACKFILL_DAYS)
    total = 0
    log.info(
        f"Backfilling up to {BACKFILL_DAYS} days of history "
        f"for {guild.name}..."
    )

    for channel in guild.text_channels:
        if channel.name in IGNORED_CHANNELS:
            continue
        batch: list[tuple] = []
        try:
            async for msg in channel.history(
                after=cutoff, limit=None, oldest_first=True
            ):
                if msg.author.bot or not msg.content.strip():
                    continue
                batch.append((
                    str(msg.id), str(guild.id), str(channel.id),
                    channel.name, msg.author.display_name,
                    msg.content, msg.created_at.isoformat(),
                ))
                if len(batch) >= 500:
                    store_messages_batch(batch)
                    total += len(batch)
                    batch = []
            if batch:
                store_messages_batch(batch)
                total += len(batch)
        except discord.Forbidden:
            log.warning(f"  Backfill: no permission for #{channel.name}")
        except Exception as e:
            log.error(f"  Backfill error in #{channel.name}: {e}")
        await asyncio.sleep(1)

    log.info(f"Backfill complete for {guild.name}: {total} messages stored")


# ---------------------------------------------------------------------------
# GitHub repo context (fetches from API when configured)
# ---------------------------------------------------------------------------

_repo_context_cache: dict[str, str] = {}  # path -> content
_repo_context_fetched_at: Optional[datetime] = None
REPO_CACHE_TTL_MINUTES = 5


async def _fetch_github_contents(owner: str, repo: str, path: str, headers: dict) -> Optional[Union[dict, list]]:
    """Fetch file or directory contents from GitHub API."""
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}" if path else f"https://api.github.com/repos/{owner}/{repo}/contents/"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    return None
                return await resp.json()
    except Exception as e:
        log.warning(f"GitHub API error for {owner}/{repo}/{path}: {e}")
        return None


def _format_dir_listing(items: list, indent: str = "") -> str:
    """Format directory contents as a tree-like listing."""
    lines = []
    for item in sorted(items, key=lambda x: (x.get("type", "") != "dir", x.get("name", "").lower())):
        name = item.get("name", "?")
        item_type = item.get("type", "file")
        prefix = "📁 " if item_type == "dir" else "📄 "
        lines.append(f"{indent}{prefix}{name}")
    return "\n".join(lines) if lines else "(empty)"


async def fetch_repo_context() -> str:
    """Fetch repo files and directory structure from GitHub API. Supports multiple repos."""
    if not GITHUB_TOKEN or not GITHUB_REPOS:
        return ""

    global _repo_context_cache, _repo_context_fetched_at
    now = datetime.now(timezone.utc)
    if _repo_context_fetched_at and (now - _repo_context_fetched_at).total_seconds() < REPO_CACHE_TTL_MINUTES * 60:
        if _repo_context_cache:
            parts = [f"=== {k} ===\n{v}" for k, v in sorted(_repo_context_cache.items())]
            return "\n\n".join(parts)
        return ""

    headers = {
        "Accept": "application/vnd.github.v3+json",
        "Authorization": f"Bearer {GITHUB_TOKEN}",
    }
    all_parts: list[str] = []
    total_chars = 0

    for repo_spec in GITHUB_REPOS:
        if total_chars >= REPO_CONTEXT_MAX_CHARS:
            break
        if "/" not in repo_spec:
            continue
        owner, repo = repo_spec.split("/", 1)
        repo_label = f"{owner}/{repo}"

        # 1. Fetch root directory structure (so bot knows folders/files)
        if INCLUDE_REPO_FOLDER_STRUCTURE:
            root_data = await _fetch_github_contents(owner, repo, "", headers)
            if isinstance(root_data, list):
                dir_listing = _format_dir_listing(root_data)
                block = f"=== {repo_label} (directory structure) ===\n{dir_listing}"
                all_parts.append(block)
                total_chars += len(block)
                _repo_context_cache[f"{repo_label}:structure"] = dir_listing

        # 2. Fetch specific files
        for rel_path in REPO_CONTEXT_FILES:
            if total_chars >= REPO_CONTEXT_MAX_CHARS:
                break
            data = await _fetch_github_contents(owner, repo, rel_path, headers)
            if isinstance(data, dict) and data.get("type") == "file":
                content_b64 = data.get("content", "")
                if content_b64:
                    content = base64.b64decode(content_b64).decode("utf-8", errors="replace")
                    if len(content) > 15000:
                        content = content[:15000] + "\n... (truncated)"
                    block = f"=== {repo_label}/{rel_path} ===\n{content}"
                    all_parts.append(block)
                    total_chars += len(block)
                    _repo_context_cache[f"{repo_label}:{rel_path}"] = content

    _repo_context_fetched_at = now
    return "\n\n".join(all_parts) if all_parts else ""


def invalidate_repo_cache():
    """Call when webhook receives a push — forces fresh fetch on next request."""
    global _repo_context_cache, _repo_context_fetched_at
    _repo_context_cache.clear()
    _repo_context_fetched_at = None


# ---------------------------------------------------------------------------
# Project context — reads all past summaries from the summary channel
# ---------------------------------------------------------------------------

async def fetch_project_context(guild: discord.Guild) -> str:
    """Read all past bot-posted summaries from the summary channel."""
    channel = find_summary_channel(guild)
    if channel is None:
        return ""

    summaries = []
    async for msg in channel.history(limit=200, oldest_first=True):
        if msg.author.id == bot.user.id and msg.content.strip():
            summaries.append(msg.content)

    return "\n\n---\n\n".join(summaries)


# ---------------------------------------------------------------------------
# Core summary routine (reusable by both scheduled task and command)
# ---------------------------------------------------------------------------

async def run_summary(guild: discord.Guild, target_date: Optional[datetime] = None):
    """Generate and post summary for a given date (defaults to today)."""
    now = datetime.now(timezone.utc)
    if target_date is None:
        target_date = now

    after = target_date.replace(hour=0, minute=0, second=0, microsecond=0)
    before = after + timedelta(days=1)

    date_str = after.strftime("%A, %B %d, %Y")
    log.info(f"Generating summary for {date_str}...")

    # Collect messages
    channel_messages = await collect_all_messages(guild, after, before)

    if not channel_messages:
        log.info("No messages found today. Skipping summary.")
        return None

    total_msgs = sum(
        text.count("\n") + 1 for text in channel_messages.values()
    )
    log.info(f"Collected ~{total_msgs} messages across {len(channel_messages)} channels")

    # Generate summary (include repo context if configured)
    repo_context = await fetch_repo_context()
    summary = generate_summary(channel_messages, date_str, repo_context)

    # Post it
    target_channel = find_summary_channel(guild)
    if target_channel is None:
        log.error(
            f"Could not find #{SUMMARY_CHANNEL_NAME}. "
            f"Create the channel or set SUMMARY_CHANNEL in .env"
        )
        return summary

    date_str_header = datetime.now(timezone.utc).strftime("%A, %B %d, %Y")
    header = f"## 📋 Daily Summary — {date_str_header}\n\n"
    await split_and_send(target_channel, header + summary)
    log.info(f"Summary posted to #{target_channel.name}")
    return summary


# ---------------------------------------------------------------------------
# GitHub webhook server (runs alongside bot when GITHUB_WEBHOOK_SECRET is set)
# ---------------------------------------------------------------------------

async def run_webhook_server():
    """Start HTTP server for GitHub webhooks. Binds to PORT for Railway."""
    from aiohttp import web

    async def handle_health(request: web.Request) -> web.Response:
        """Health check for Railway — returns 200 so the service is considered up."""
        return web.Response(status=200, text="OK")

    async def handle_root_post(request: web.Request) -> web.Response:
        """If webhook is sent to root by mistake, guide user to correct URL."""
        return web.Response(
            status=200,
            text="Webhook received at root. Configure GitHub webhook URL to: /webhook/github",
        )

    async def handle_github_webhook(request: web.Request) -> web.Response:
        if request.method != "POST":
            return web.Response(status=200, text="Webhook endpoint — GitHub sends POST requests here.")

        body = await request.read()
        sig_header = request.headers.get("X-Hub-Signature-256", "")
        if not sig_header or not GITHUB_WEBHOOK_SECRET:
            return web.Response(status=403, text="Missing signature or secret")

        expected = "sha256=" + hmac.new(
            GITHUB_WEBHOOK_SECRET.encode(),
            body,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, sig_header):
            return web.Response(status=403, text="Invalid signature")

        try:
            payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            return web.Response(status=400, text="Invalid JSON")

        event = request.headers.get("X-GitHub-Event", "")
        if event == "push":
            invalidate_repo_cache()
            log.info("GitHub push received — repo cache invalidated")

        return web.Response(status=200, text="OK")

    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_post("/", handle_root_post)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/webhook/github", handle_github_webhook)
    app.router.add_post("/webhook/github", handle_github_webhook)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info(f"Webhook server listening on port {port}")
    await asyncio.Event().wait()  # Keep task alive


# ---------------------------------------------------------------------------
# Scheduled daily task
# ---------------------------------------------------------------------------

@tasks.loop(minutes=1)
async def daily_summary_loop():
    """Check every minute if it's time to post the daily summary."""
    now = datetime.now(timezone.utc)
    if now.hour == SUMMARY_HOUR and now.minute == SUMMARY_MINUTE:
        for guild in bot.guilds:
            try:
                await run_summary(guild)
            except Exception as e:
                log.error(f"Failed to generate summary for {guild.name}: {e}")
        # Sleep 60s to avoid double-triggering
        await asyncio.sleep(60)


@daily_summary_loop.before_loop
async def before_daily_summary():
    await bot.wait_until_ready()
    log.info(
        f"Daily summary scheduled for {SUMMARY_HOUR:02d}:{SUMMARY_MINUTE:02d} UTC"
    )


# ---------------------------------------------------------------------------
# Bot commands
# ---------------------------------------------------------------------------

@bot.event
async def on_ready():
    log.info(f"Logged in as {bot.user} (ID: {bot.user.id})")
    log.info(f"Connected to {len(bot.guilds)} guild(s)")
    for guild in bot.guilds:
        log.info(f"  - {guild.name} ({guild.member_count} members)")
        target = find_summary_channel(guild)
        if target:
            log.info(f"    Summary channel: #{target.name}")
        else:
            log.warning(
                f"    ⚠ No #{SUMMARY_CHANNEL_NAME} channel found! "
                f"Create one or set SUMMARY_CHANNEL in .env"
            )
        if guild.id not in _backfill_done:
            _backfill_done.add(guild.id)
            bot.loop.create_task(backfill_messages(guild))
    if not daily_summary_loop.is_running():
        daily_summary_loop.start()

    # Webhook server is started at process startup (see main()), not here


@bot.event
async def on_message(msg: discord.Message):
    """Capture every non-bot message into the database in real time."""
    if not msg.author.bot and msg.guild and msg.content.strip():
        channel_name = getattr(msg.channel, "name", None)
        if channel_name and channel_name not in IGNORED_CHANNELS:
            store_message(
                str(msg.id), str(msg.guild.id),
                str(msg.channel.id), channel_name,
                msg.author.display_name, msg.content,
                msg.created_at.isoformat(),
            )
    await bot.process_commands(msg)


@bot.command(name="today")
async def cmd_today(ctx: commands.Context):
    """!today — Generate a summary for today immediately."""
    thread = await get_or_create_thread(ctx, "Today's Summary")
    await thread.send("⏳ Generating summary... this may take a minute.")
    try:
        summary = await run_summary(ctx.guild)
        if summary is None:
            await thread.send("No messages found today.")
        else:
            await thread.send("✅ Summary posted to #{}".format(SUMMARY_CHANNEL_NAME))
    except Exception as e:
        log.error(f"Manual summary failed: {e}")
        await thread.send(f"❌ Error generating summary: {e}")


@bot.command(name="yesterday")
async def cmd_yesterday(ctx: commands.Context):
    """!yesterday — Generate a summary for yesterday."""
    thread = await get_or_create_thread(ctx, "Yesterday's Summary")
    await thread.send("⏳ Generating yesterday's summary...")
    try:
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        summary = await run_summary(ctx.guild, target_date=yesterday)
        if summary is None:
            await thread.send("No messages found yesterday.")
        else:
            await thread.send("✅ Summary posted to #{}".format(SUMMARY_CHANNEL_NAME))
    except Exception as e:
        log.error(f"Manual summary failed: {e}")
        await thread.send(f"❌ Error generating summary: {e}")


@bot.command(name="query")
async def cmd_query(ctx: commands.Context, *, question: str = ""):
    """!query <question> — Ask a question about the project."""
    if not question:
        await ctx.reply("Usage: `!query <your question>`")
        return

    thread = await get_or_create_thread(ctx, question[:100])
    await thread.send("🤔 Searching...")
    try:
        guild_id = str(ctx.guild.id)

        relevant = search_messages(guild_id, question, limit=80)
        recent = get_recent_messages(guild_id, days=7, limit=300)
        summaries = await fetch_project_context(ctx.guild)

        relevant_block = _format_db_messages(
            relevant, "MESSAGES MATCHING YOUR QUERY")
        recent_block = _format_db_messages(
            recent, "RECENT SERVER ACTIVITY (last 7 days)")
        summary_block = (
            f"=== DAILY PROGRESS SUMMARIES ===\n{summaries}"
            if summaries else ""
        )

        repo_block = await fetch_repo_context()
        repo_section = f"=== REPOSITORY CODEBASE ===\n{repo_block}" if repo_block else ""

        context = "\n\n".join(
            b for b in [relevant_block, recent_block, summary_block, repo_section] if b
        )

        context_section = ""
        if context.strip():
            context_section = f"""Below is project context from the team's Discord server and repository. Use it when the question is about the project.
When referencing specific messages, include the hyperlink (provided as <https://discord.com/channels/...>).

{context}"""

        prompt = f"""You are a knowledgeable assistant for a project team's Discord server. You have access to:

1. Project context — messages and daily summaries from the team's Discord (provided below if relevant results were found).
2. {"Repository codebase — key files and directory structure from the project repo (provided below). " if repo_block else ""}Use the provided context to answer. If the question is about the repo, code, or project structure, you MUST use the repository context. For questions not covered by the context, use your general knowledge.

{FORMATTING_RULES}

{context_section}

Question: {question}

Answer concisely."""

        log.info(f"!query: {question} ({len(prompt)} chars)")
        response = openai_client.chat.completions.create(
            model=OPENAI_MODEL,
            max_completion_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        answer = _extract_text(response)
        await split_and_send(thread, f"**Q:** {question}\n\n{answer}")
    except Exception as e:
        log.error(f"Query command failed: {e}")
        await thread.send(f"❌ Error: {e}")


@bot.command(name="summary")
async def cmd_summary(ctx: commands.Context):
    """!summary — Generate a high-level overview of the entire project."""
    thread = await get_or_create_thread(ctx, "Project Overview")
    await thread.send("📊 Generating project overview...")
    try:
        guild_id = str(ctx.guild.id)
        summaries = await fetch_project_context(ctx.guild)
        recent = get_recent_messages(guild_id, days=14, limit=500)
        recent_block = _format_db_messages(
            recent, "RECENT SERVER ACTIVITY (last 14 days)")

        repo_block = await fetch_repo_context()
        context = ""
        if summaries:
            context += f"=== DAILY PROGRESS SUMMARIES ===\n{summaries}\n\n"
        if recent_block:
            context += recent_block
        if repo_block:
            context += f"\n=== REPOSITORY CODEBASE ===\n{repo_block}"

        if not context.strip():
            await thread.send(
                "No project history found yet. The bot captures messages "
                "automatically — check back after some activity."
            )
            return

        prompt = f"""You are a project analyst. Below is the full context from a project team's Discord server, including daily summaries and recent raw messages. Write a high-level project overview that covers:

1. **The problem** the team is trying to solve (1-2 sentences)
2. **The approach / solution** being built (short paragraph)
3. **Subteams / workstreams** and who is working on what (bullet points)
4. **Current status** — what's done, what's in progress (bullet points)
5. **Key milestones** reached so far (bullet points)

Keep it concise and factual. Use only information from the provided context.
When referencing specific messages or conversations, always include the message hyperlink (provided in the context as <https://discord.com/channels/...>).

{FORMATTING_RULES}

{context}

Write the project overview now."""

        log.info("Generating total project summary...")
        response = openai_client.chat.completions.create(
            model=OPENAI_MODEL,
            max_completion_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
        )
        overview = _extract_text(response)
        await split_and_send(thread, f"## 📊 Project Overview\n\n{overview}")
    except Exception as e:
        log.error(f"Total summary failed: {e}")
        await thread.send(f"❌ Error: {e}")


@bot.command(name="help")
async def cmd_help(ctx: commands.Context):
    """!help — Show available commands."""
    help_text = """**📋 Summary Bot Commands**

`!today` — Generate today's summary
`!yesterday` — Generate yesterday's summary
`!query <question>` — Ask a question about the project (searches all message history)
`!summary` — High-level overview of the entire project
`!help` — Show this message

The bot captures all server messages for context and posts an automatic summary every day at {hour:02d}:{minute:02d} UTC in #{channel}.
""".format(
        hour=SUMMARY_HOUR,
        minute=SUMMARY_MINUTE,
        channel=SUMMARY_CHANNEL_NAME,
    )
    await ctx.send(help_text)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

async def _async_main():
    """Start webhook server immediately (for Railway), then run the bot."""
    if GITHUB_WEBHOOK_SECRET:
        asyncio.create_task(run_webhook_server())
        log.info("Webhook server starting on port %s", os.getenv("PORT", "8080"))
    await bot.start(DISCORD_TOKEN)


def main():
    if not DISCORD_TOKEN:
        log.error("DISCORD_TOKEN not set. Check your .env file.")
        return
    if not OPENAI_API_KEY:
        log.error("OPENAI_API_KEY not set. Check your .env file.")
        return

    init_db()
    log.info("Starting Summary Bot...")

    if GITHUB_WEBHOOK_SECRET:
        # Start webhook server immediately so Railway gets a response before Discord connects
        asyncio.run(_async_main())
    else:
        bot.run(DISCORD_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
