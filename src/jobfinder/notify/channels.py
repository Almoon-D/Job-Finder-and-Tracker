"""Notification channels: Telegram, Discord, e-mail (SMTP), ntfy and Apprise."""

from __future__ import annotations

import asyncio
import html
import json
import os
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .. import log
from ..i18n import t
from ..sources.http import HttpError
from ..tracker.buttons import GROUP_BUTTONS, GROUP_ROWS, TEST_ID, grouped_keyboard, job_id, keyboard
from .base import Channel, ChannelError, Notification
from .routing import Plan, deliver_plans


def env(name: str) -> str:
    return os.environ.get(name, "").strip()


def api_reason(exc: HttpError) -> str:
    """'HTTP 400: chat not found': the API's own error text (Telegram ``description``, Discord ``message``).

    It never holds ids or secrets, so it can go to the public log; the raw response never does.
    """
    try:
        data = json.loads(exc.body)
    except ValueError:
        data = None
    text = (data.get("description") or data.get("message")) if isinstance(data, dict) else None
    if exc.status is None:
        return str(exc)
    return f"HTTP {exc.status}" + (f": {text[:200]}" if isinstance(text, str) and text else "")


def chunk(parts: list[str], limit: int, sep: str = "\n\n") -> list[str]:
    """Join parts into messages no longer than ``limit`` characters."""
    out: list[str] = []
    cur = ""
    for p in parts:
        p = p[:limit]
        candidate = f"{cur}{sep}{p}" if cur else p
        if len(candidate) > limit:
            out.append(cur)
            cur = p
        else:
            cur = candidate
    if cur:
        out.append(cur)
    return out


def footer_lines(n: Notification) -> list[str]:
    if n.report is not None:
        return list(n.report.footer)
    lines = [n.sources_line] if n.show_sources else []
    if n.also_elsewhere:
        lines.insert(0, t(n.lang, "elsewhere", n=n.also_elsewhere))
    if n.hidden_count:
        lines.insert(0, t(n.lang, "more", n=n.hidden_count))
    if n.waiting:
        lines.insert(0, t(n.lang, "waiting", n=n.waiting))
    if n.problems:
        lines.append(f"⚠️ {t(n.lang, 'health')}: " + "; ".join(n.problems))
    return lines


# --------------------------------------------------------------------- Telegram
class Telegram(Channel):
    name = "telegram"
    LIMIT = 4000
    posted = 0  # messages delivered so far: a chat that fails before its first one can be replaced by another

    def enabled(self) -> bool:
        return self.config.notify.telegram.enabled

    def _grouped_parts(self, n: Notification) -> list[str]:
        """One part per job line; a section heading travels with its first line (never orphaned)."""
        e = html.escape
        parts = []
        for heading, jobs in n.sections():
            for i, job in enumerate(jobs):
                line = f'• <a href="{e(job.url, quote=True)}">{e(job.title[:150])}</a> — {e(n.compact_meta(job))}'
                parts.append(f"\n<b>{e(heading)}</b>\n{line}" if i == 0 else line)
        return parts

    def _numbered_parts(self, n: Notification) -> list[tuple[str, object, int]]:
        """Grouped digest with buttons: (text, job, number). Only real jobs are numbered (they get a ✅ ❌ row)."""
        e = html.escape
        parts, number = [], 0
        for heading, jobs in n.sections():
            for i, job in enumerate(jobs):
                mark = "•"
                if job.kind == "job":
                    number += 1
                    mark = f"{number}."
                line = f'{mark} <a href="{e(job.url, quote=True)}">{e(job.title[:150])}</a> — {e(n.compact_meta(job))}'
                parts.append((f"\n<b>{e(heading)}</b>\n{line}" if i == 0 else line, job, number if job.kind == "job" else 0))
        return parts

    def _pack_numbered(self, head: str, parts: list[tuple[str, object, int]], foot: str) -> list[tuple[str, list]]:
        """Messages of at most LIMIT characters and GROUP_ROWS button rows: [(text, [(job, number), ...])]."""
        out: list[tuple[str, list]] = []
        cur, jobs = head, []
        for text, job, number in parts:
            text = text[: self.LIMIT]
            if len(cur) + 1 + len(text) > self.LIMIT or (number and len(jobs) >= GROUP_ROWS):
                out.append((cur, jobs))
                cur, jobs = text, []
            else:
                cur = f"{cur}\n{text}"
            if number:
                jobs.append((job, number))
        if foot:
            if len(cur) + 1 + len(foot) > self.LIMIT:
                out.append((cur, jobs))
                cur, jobs = foot, []
            else:
                cur = f"{cur}\n{foot}"
        out.append((cur, jobs))
        return out

    def _job_html(self, n: Notification, job) -> str:
        e = html.escape
        head = f'<b>{e(n.job_heading(job))}</b>'
        meta = "\n".join(e(line) for line in n.job_meta(job))
        link = f'🔗 <a href="{e(job.url, quote=True)}">{e(t(n.lang, "view"))}</a>'
        return f"{head}\n{meta}\n{link}"

    def _report_parts(self, n: Notification) -> list[str]:
        e = html.escape
        assert n.report is not None
        return [f"<b>{e(heading)}</b>\n" + "\n".join(e(line) for line in lines) for heading, lines in n.report.sections]

    async def _send(self, token: str, chat: str, text: str, silent: bool, markup: dict | None = None,
                    thread: int | None = None) -> dict:
        """Send one message (to a topic of the group when ``thread`` is set); returns Telegram's ``result`` (the
        sent message) or {}."""
        cfg = self.config.notify.telegram
        payload = {"chat_id": chat, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": cfg.disable_preview, "disable_notification": silent}
        if markup:
            payload["reply_markup"] = markup
        if thread:  # the General topic has no thread id
            payload["message_thread_id"] = thread
        try:
            data = await self.http.post_json(f"https://api.telegram.org/bot{token}/sendMessage", json=payload)
        except HttpError as exc:
            raise ChannelError(api_reason(exc)) from exc
        self.posted += 1
        result = data.get("result") if isinstance(data, dict) else None
        return result if isinstance(result, dict) else {}

    async def send(self, n: Notification) -> None:
        cfg = self.config.notify.telegram
        token, chat = env(cfg.bot_token_env), env(cfg.chat_id_env)
        if not token or not chat:
            raise ChannelError(f"missing {cfg.bot_token_env} or {cfg.chat_id_env}")
        dest = self.destinations
        if dest is None or not self.router.active or not await dest.telegram_ready():
            await self._deliver(n, token, chat)
            return

        async def one(plan: Plan) -> None:
            thread, before = await dest.telegram_topic(plan.route), self.posted
            try:
                await self._deliver(plan.notification, token, chat, thread)
            except ChannelError:
                catch_all = await dest.telegram_topic(self.config.notify.routing.other)
                if self.posted != before or catch_all == thread or n.test:
                    raise
                log.warn("notify/telegram: a topic refused the message; sent to the catch-all one")
                await self._deliver(plan.notification, token, chat, catch_all)

        await deliver_plans("telegram", self.router.plan(n), one, test=n.test, pause=1.1)

    async def _deliver(self, n: Notification, token: str, chat: str, thread: int | None = None) -> None:
        header = f"<b>{html.escape(n.title)}</b>"
        footer = "\n".join(html.escape(x) for x in footer_lines(n))
        silent = n.silent or (n.empty and n.priority != "high")
        if n.test:
            text, markup = f"{header}\n{html.escape(t(n.lang, 'test_body'))}", None
            if n.buttons:  # the tracker's buttons, to try the whole loop (press → sync → marked)
                text += f"\n\n{html.escape(t(n.lang, 'test_buttons'))}"
                markup = keyboard(TEST_ID, None, n.lang)
            await self._send(token, chat, text, False, markup, thread=thread)
            return
        if n.report is not None:
            for i, text in enumerate(chunk([p for p in (header, *self._report_parts(n), footer) if p], self.LIMIT)):
                if i:
                    await asyncio.sleep(1.1)
                await self._send(token, chat, text, False, thread=thread)
            return
        if n.format == "per_job" and not n.empty:
            await self._send(token, chat, header, False, thread=thread)
            for job in n.shown:
                await asyncio.sleep(1.1)  # Telegram allows ~1 message/second per chat
                jid = job_id(job.key) if n.buttons and job.kind == "job" else None
                markup = keyboard(jid, n.tracker_status.get(jid), n.lang) if jid else None
                sent = await self._send(token, chat, self._job_html(n, job), False, markup, thread=thread)
                if jid and sent.get("message_id"):
                    sent_chat = str((sent.get("chat") or {}).get("id") or chat)
                    n.sent.append((jid, job.key, sent_chat, int(sent["message_id"])))
            if n.hidden_count or n.problems:
                await self._send(token, chat, footer, True, thread=thread)
            return
        if n.format == "grouped" and not n.empty and n.buttons and any(j.kind == "job" for j in n.shown):
            head = f"{header}\n{html.escape(t(n.lang, 'btn_hint'))}"
            for i, (text, jobs) in enumerate(self._pack_numbered(head, self._numbered_parts(n), f"\n{footer}")):
                if i:
                    await asyncio.sleep(1.1)
                jids = [job_id(j.key) for j, _ in jobs]
                markup = grouped_keyboard(jids, n.tracker_status, jobs[0][1]) if jobs else None
                sent = await self._send(token, chat, text, silent, markup, thread=thread)
                if markup and sent.get("message_id"):
                    sent_chat, mid = str((sent.get("chat") or {}).get("id") or chat), int(sent["message_id"])
                    n.layouts.append((sent_chat, mid, jids, jobs[0][1]))
                    n.sent.extend((jid, j.key, sent_chat, mid) for jid, (j, _) in zip(jids, jobs, strict=True))
            return
        if n.format == "grouped" and not n.empty:
            messages = chunk([header, *self._grouped_parts(n), f"\n{footer}"], self.LIMIT, sep="\n")
        else:
            messages = chunk([header] + [self._job_html(n, j) for j in n.shown] + [footer], self.LIMIT)
        for i, text in enumerate(messages):
            if i:
                await asyncio.sleep(1.1)
            await self._send(token, chat, text, silent, thread=thread)


# ---------------------------------------------------------------------- Discord
def pack_embeds(embeds: list[dict], max_embeds: int = 10, max_chars: int = 6000) -> list[list[dict]]:
    """Split embeds into messages within Discord's limits (10 embeds and 6000 characters per message)."""

    def size(e: dict) -> int:
        return len(e.get("title", "")) + len(e.get("description", "")) + len((e.get("footer") or {}).get("text", ""))

    out: list[list[dict]] = []
    cur: list[dict] = []
    total = 0
    for e in embeds:
        if cur and (len(cur) >= max_embeds or total + size(e) > max_chars):
            out.append(cur)
            cur, total = [], 0
        cur.append(e)
        total += size(e)
    if cur:
        out.append(cur)
    return out


class Discord(Channel):
    name = "discord"
    DESCRIPTION = 4096
    SILENT = 4096  # message flag: delivered without a notification
    posted = 0  # messages delivered so far: a chat that fails before its first one can be replaced by another

    def enabled(self) -> bool:
        return self.config.notify.discord.enabled

    def _grouped_embeds(self, n: Notification, color: int) -> list[dict]:
        embeds = []
        for heading, jobs in n.sections():
            lines = [f"• [{j.title[:150].replace(']', ')')}]({j.url}) — {n.compact_meta(j)}"[:1000] for j in jobs]
            # A long section continues in another embed with the same title.
            for block in chunk(lines, self.DESCRIPTION, sep="\n"):
                embeds.append({"title": heading[:256], "description": block, "color": color})
        return embeds

    API = "https://discord.com/api/v10"
    REACTIONS = tuple(icon for _, icon in GROUP_BUTTONS)

    def _bot_credentials(self, n: Notification, channel: str | None = None) -> tuple[str, str] | None:
        """(token, channel id) when this alert should go out through the bot, with ✅ ❌ reactions.

        ``channel``: the chat a routed notification goes to (default: DISCORD_CHANNEL_ID)."""
        cfg = self.config.notify.discord
        if not (cfg.bot and n.buttons and n.jobs and n.report is None and not n.test):
            return None
        token, channel = env(cfg.bot_token_env), channel or env(cfg.channel_id_env)
        if token and channel:
            return token, channel
        log.warn(f"notify/discord: missing {cfg.bot_token_env} or {cfg.channel_id_env}; sending the webhook digest")
        return None

    async def _bot(self, method: str, token: str, path: str, **kwargs):
        try:
            resp = await self.http.request(method, f"{self.API}{path}", headers={"Authorization": f"Bot {token}"},
                                           **kwargs)
        except HttpError as exc:
            raise ChannelError(f"Discord bot: {api_reason(exc)}") from exc
        self.posted += 1
        return resp

    async def _send_bot(self, n: Notification, token: str, channel: str, color: int) -> None:
        """One message per job (an embed) with ✅ ❌ already added; the tracker reads the reactions."""
        footer = "\n".join(footer_lines(n))[:2000]
        await self._bot("POST", token, f"/channels/{channel}/messages",
                        json={"content": f"**{n.title}**\n{t(n.lang, 'btn_hint')}"[:2000]})
        if n.format == "grouped":
            ordered = [(heading, j) for heading, jobs in n.sections() for j in jobs]
        else:
            ordered = [("", j) for j in n.shown]
        for heading, job in ordered:
            await asyncio.sleep(1.1)  # Discord allows 5 messages / 5 s per channel
            embed = {"title": n.job_heading(job)[:256], "url": job.url,
                     "description": "\n".join(n.job_meta(job))[:4000], "color": color}
            if heading:
                embed["author"] = {"name": heading[:256]}
            resp = await self._bot("POST", token, f"/channels/{channel}/messages", json={"embeds": [embed]})
            message = resp.json() if resp.content else {}
            message_id = int(message["id"]) if str(message.get("id", "")).isdigit() else None
            if message_id is None or job.kind != "job":
                continue
            n.sent.append((job_id(job.key), job.key, f"discord:{channel}", message_id))
            for icon in self.REACTIONS:
                try:
                    await self._bot("PUT", token,
                                    f"/channels/{channel}/messages/{message_id}/reactions/{quote(icon)}/@me")
                except Exception as exc:  # the bot may lack Add Reactions: the message is still delivered
                    log.detail(f"discord: reaction failed: {exc!r}")
                await asyncio.sleep(0.3)
        if footer:
            await self._bot("POST", token, f"/channels/{channel}/messages", json={"content": footer})

    async def send(self, n: Notification) -> None:
        dest = self.destinations
        if dest is not None and self.router.active and dest.discord_ready:
            token = env(self.config.notify.discord.bot_token_env)

            async def one(plan: Plan) -> None:
                channel, before = await dest.discord_channel(plan.route), self.posted
                try:
                    await self._deliver(plan.notification, channel, token)
                except ChannelError:
                    catch_all = await dest.discord_channel(self.config.notify.routing.other)
                    if self.posted != before or catch_all == channel or n.test:
                        raise
                    log.warn("notify/discord: a channel refused the message; sent to the catch-all one")
                    await self._deliver(plan.notification, catch_all, token)

            await deliver_plans("discord", self.router.plan(n), one, test=n.test)
            return
        await self._deliver(n)

    async def _deliver(self, n: Notification, channel: str | None = None, token: str = "") -> None:
        """One notification to one chat. ``channel``: a routed chat, always through the bot. Without it: the bot's
        chat when it can carry reactions, else the webhook."""
        color = 0xF5A623 if n.priority == "high" else 0x2F80ED
        bot = self._bot_credentials(n, channel)
        if bot:
            await self._send_bot(n, *bot, color)
            return
        if channel:

            async def post(payload: dict) -> None:
                await self._bot("POST", token, f"/channels/{channel}/messages", json=payload)
        else:
            url = env(self.config.notify.discord.webhook_env)
            if not url:
                raise ChannelError(f"missing {self.config.notify.discord.webhook_env}")

            async def post(payload: dict) -> None:
                await self.http.request("POST", url, json=payload)

        await self._send_embeds(n, color, post)

    async def _send_embeds(self, n: Notification, color: int, post) -> None:
        flags = {"flags": self.SILENT} if n.silent else {}
        if n.test:
            await post({"content": f"**{n.title}**\n{t(n.lang, 'test_body')}"})
            return
        if n.report is not None:
            embeds = [{"title": heading[:256], "description": ("\n".join(lines) or "—")[: self.DESCRIPTION],
                       "color": color} for heading, lines in n.report.sections]
        elif n.format == "grouped":
            embeds = self._grouped_embeds(n, color)
        else:
            embeds = [
                {
                    "title": n.job_heading(j)[:256],
                    "url": j.url,
                    "description": "\n".join(n.job_meta(j))[:4000],
                    "color": color,
                }
                for j in n.shown
            ]
        content = f"**{n.title}**"
        footer = "\n".join(footer_lines(n))[:2048]
        if not embeds:
            await post({"content": "\n".join(x for x in (content, footer) if x)[:2000], **flags})
            return
        if footer:  # a routed chat can have none, and Discord rejects an embed footer without text
            embeds[-1]["footer"] = {"text": footer}
        for i, batch in enumerate(pack_embeds(embeds)):
            payload: dict = {"embeds": batch, **flags}
            if i == 0:
                payload["content"] = content[:2000]
            await post(payload)
            await asyncio.sleep(0.6)

# ------------------------------------------------------------------------ Email
_TEMPLATES = Environment(
    loader=FileSystemLoader(str(Path(__file__).parent / "templates")),
    autoescape=select_autoescape(["html"]),
)


class Email(Channel):
    name = "email"

    def enabled(self) -> bool:
        return self.config.notify.email.enabled

    def render(self, n: Notification) -> tuple[str, str]:
        text_parts = [n.title, ""]
        if n.report is not None:
            for heading, lines in n.report.sections:
                text_parts += [f"== {heading} ==", *lines, ""]
        elif n.format == "grouped":
            for heading, jobs in n.sections():
                text_parts += [f"== {heading} ==", ""]
                for j in jobs:
                    text_parts += [n.job_heading(j), *n.job_meta(j), j.url, ""]
        else:
            for j in n.shown:
                text_parts += [n.job_heading(j), *n.job_meta(j), j.url, ""]
        text_parts += footer_lines(n)
        if n.test:
            text_parts = [n.title, t(n.lang, "test_body")]
        html_body = _TEMPLATES.get_template("email.html").render(n=n, t=lambda k, **kw: t(n.lang, k, **kw),
                                                                footer=footer_lines(n))
        return "\n".join(text_parts), html_body

    def _send_sync(self, msg: EmailMessage, host: str, port: int, user: str, password: str) -> None:
        context = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=context, timeout=60) as s:
                if user:
                    s.login(user, password)
                s.send_message(msg)
            return
        with smtplib.SMTP(host, port, timeout=60) as s:
            if self.config.notify.email.starttls:
                s.starttls(context=context)
            if user:
                s.login(user, password)
            s.send_message(msg)

    async def send(self, n: Notification) -> None:
        cfg = self.config.notify.email
        host, user, password = env(cfg.host_env), env(cfg.user_env), env(cfg.password_env)
        port = int(env(cfg.port_env) or 587)
        to = cfg.to or [x.strip() for x in env(cfg.to_env).split(",") if x.strip()]
        if not host or not to:
            raise ChannelError(f"missing {cfg.host_env} or recipients")
        text, html_body = self.render(n)
        msg = EmailMessage()
        msg["Subject"] = n.title
        msg["From"] = cfg.from_addr or user
        msg["To"] = ", ".join(to)
        if n.priority == "high":
            msg["X-Priority"] = "1"
            msg["Importance"] = "high"
        msg.set_content(text)
        msg.add_alternative(html_body, subtype="html")
        await asyncio.to_thread(self._send_sync, msg, host, port, user, password)


# ------------------------------------------------------------------------- ntfy
class Ntfy(Channel):
    name = "ntfy"

    def enabled(self) -> bool:
        return self.config.notify.ntfy.enabled

    async def _post(self, server: str, topic: str, title: str, body: str, priority: int, click: str | None,
                    token: str) -> None:
        """Publish via ntfy's JSON API (supports UTF-8 titles and Markdown)."""
        body = body.encode()[:3900].decode(errors="ignore")  # ntfy's limit is 4096 bytes, not characters
        payload = {"topic": topic, "title": title, "message": body, "priority": priority,
                   "markdown": True, "tags": ["briefcase"]}
        if click:
            payload["click"] = click
        auth = {"Authorization": f"Bearer {token}"} if token else {}
        await self.http.request("POST", server, json=payload, headers=auth)

    async def send(self, n: Notification) -> None:
        cfg = self.config.notify.ntfy
        topic, token = env(cfg.topic_env), env(cfg.token_env)
        if not topic:
            raise ChannelError(f"missing {cfg.topic_env}")
        server = cfg.server.rstrip("/")
        prio = 5 if n.priority == "high" else 3
        if n.test:
            await self._post(server, topic, n.title, t(n.lang, "test_body"), prio, None, token)
            return
        if n.report is not None:
            # The footer (where the full report is) goes first: long bodies are cut at ntfy's 4 KB limit.
            lines = [*footer_lines(n), ""]
            for heading, rows in n.report.sections:
                lines += [f"**{heading}**", *[f"- {r}" for r in rows], ""]
            await self._post(server, topic, n.title, "\n".join(lines), 3, None, token)
            return
        if n.format == "per_job" and n.jobs and len(n.shown) <= 10:
            for j in n.shown:
                await self._post(server, topic, n.job_heading(j), "\n".join(n.job_meta(j)), prio, j.url, token)
            if n.hidden_count or n.problems:
                await self._post(server, topic, n.title, "\n".join(footer_lines(n)), 2, None, token)
            return
        if n.format == "grouped":
            lines = []
            for heading, jobs in n.sections():
                lines += [f"**{heading}**"] + [f"- [{j.title}]({j.url}) · {n.compact_meta(j)}" for j in jobs]
        else:
            lines = [f"- [{n.job_heading(j)}]({j.url}) · {n.when(j)}" for j in n.shown]
        body = "\n".join(lines + [""] + footer_lines(n))
        await self._post(server, topic, n.title, body, 2 if n.empty else prio,
                         n.jobs[0].url if len(n.jobs) == 1 else None, token)


# ---------------------------------------------------------------------- Apprise
class AppriseChannel(Channel):
    name = "apprise"

    def enabled(self) -> bool:
        return self.config.notify.apprise.enabled

    async def send(self, n: Notification) -> None:
        urls = [u.strip() for u in env(self.config.notify.apprise.urls_env).split() if u.strip()]
        if not urls:
            raise ChannelError(f"missing {self.config.notify.apprise.urls_env}")
        try:
            import apprise
        except ImportError as exc:
            raise ChannelError("install the 'apprise' extra") from exc
        app = apprise.Apprise()
        for u in urls:
            app.add(u)
        body_lines = []
        if n.report is not None:
            for heading, lines in n.report.sections:
                body_lines += [f"### {heading}", *[f"- {line}" for line in lines], ""]
        elif n.format == "grouped":
            for heading, jobs in n.sections():
                body_lines += [f"### {heading}"] + [f"- [{j.title}]({j.url}) · {n.compact_meta(j)}" for j in jobs] + [""]
        else:
            for j in n.shown:
                body_lines += [f"**[{n.job_heading(j)}]({j.url})**", *n.job_meta(j), ""]
        body_lines += footer_lines(n)
        if n.test:
            body_lines = [t(n.lang, "test_body")]
        ok = await asyncio.to_thread(app.notify, title=n.title, body="\n".join(body_lines),
                                     body_format=apprise.NotifyFormat.MARKDOWN)
        if not ok:
            raise ChannelError("apprise reported a failure")


ALL_CHANNELS = [Telegram, Discord, Email, Ntfy, AppriseChannel]
