import asyncio
import hashlib
from html.parser import HTMLParser
import json
from time import time
from urllib.parse import urlsplit

import aiohttp
from astrbot.api import logger
from astrbot.api.star import StarTools
from bilibili_api import Credential, live, user
import feedparser

from .lifecycle import consume_task
from .comments import CommentMonitor, COMMENT_INTERVAL, MIN_COMMENT_INTERVAL
from .diary import DiaryMonitor, TOPIC_ID, TOPIC_NAME, details
from .diary_activity import activity_report, from_previous_version
from .diary_report import DiaryReport
from .templates import render
from .monitor_rules import RuleMonitor, normalized_rules


PLUGIN_NAME = 'astrbot_plugin_jupiter'
MAX_FEED_BYTES = 2 * 1024 * 1024
CHECK_TIMEOUT = 45.0
INDEPENDENT_GROUPS = ('live', 'comment', 'diary')


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def clean_text(value):
    parser = PlainText()
    parser.feed(value if isinstance(value, str) else '')
    parser.close()
    return ' '.join(' '.join(parser.parts).split())


def web_url(value):
    if isinstance(value, str):
        try:
            url = urlsplit(value.strip())
        except ValueError:
            return ''
        if url.scheme in {'http', 'https'} and url.netloc:
            return value.strip()
    return ''


def source_key(target, kind, value):
    return hashlib.sha256(json.dumps([target, kind, value]).encode()).hexdigest()


def sources_from_config(config):
    sources = []
    for field, kind, label in (('bili_uids', 'dynamic', 'B 站 UID'), ('bili_rooms', 'live', '直播间')):
        values = dict.fromkeys(str(value).strip() for value in config[field])
        for value in values:
            if not (value.isascii() and value.isdecimal() and int(value) > 0):
                raise ValueError(f'{label} 只能填写正整数')
            sources.append((kind, int(value), f'{label} {int(value)}'))
    for index, url in enumerate(dict.fromkeys(config['feed_urls']), start=1):
        if not web_url(url):
            raise ValueError(f'订阅源 {index} 需要填写合法的 HTTP(S) 地址')
        sources.append(('feed', url.strip(), f'订阅源 {index}'))
    if config.get('notify_own_comments') or config.get('notify_pinned_comments'):
        uids = {int(value) for uid in config.get('extra_uids', [])
                if (value := str(uid).strip()).isascii() and value.isdecimal() and 0 < len(value) <= 20 and int(value)}
        sources.extend(('comment', uid, f'作品评论 UID {uid}') for uid in sorted(uids))
    if config.get('notify_diary_likes') or config.get('notify_diary_comments'):
        sources.append(('diary', TOPIC_ID, f'{TOPIC_NAME} · 嘉然互动'))
    return sources


def dynamic_entries(data, config):
    if 'items' not in data or not isinstance(data['items'], (list, type(None))):
        raise ValueError('B 站动态返回了未识别的结构')
    entries = {}
    for item in data['items'] or []:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get('id_str', ''))
        if not item_id.isascii() or not item_id.isdecimal():
            continue
        modules = item.get('modules') or {}
        author = (modules.get('module_author') or {}).get('name') or 'UP 主'
        dynamic = modules.get('module_dynamic') or {}
        major = dynamic.get('major') or {}
        body = (dynamic.get('desc') or {}).get('text') or (major.get('archive') or {}).get('title')
        if not body:
            opus = major.get('opus') or {}
            body = opus.get('title') or (opus.get('summary') or {}).get('text')
        entries[item_id] = render(config, 'dynamic', {
            '作者': author, '正文': str(body or '发布了新动态')[:450], '链接': f'https://t.bilibili.com/{item_id}',
        })
    return [(key, entries[key]) for key in sorted(entries, key=int)[-30:]]


def feed_entries(body, source_url, config=None):
    if body.lstrip().startswith(b'{') or body.startswith(b'\xef\xbb\xbf{'):
        feed = json.loads(body)
        items = feed.get('items')
        if not isinstance(items, list):
            raise ValueError('JSON 订阅源缺少 items 列表')
        title = feed.get('title')
    else:
        feed = feedparser.parse(body, response_headers={'content-location': source_url})
        if not feed.version:
            raise ValueError('无法识别 RSS 或 Atom 格式')
        items, title = feed.entries, feed.feed.get('title')
    entries = {}
    for item in reversed(items[:30]):
        if not isinstance(item, dict):
            continue
        link = web_url(item.get('link') or item.get('url') or item.get('external_url'))
        identity = item.get('id') or item.get('guid') or link or item.get('title')
        if not identity:
            continue
        key = hashlib.sha256(str(identity).encode()).hexdigest()
        headline = clean_text(item.get('title')) or '有新条目'
        summary = clean_text(item.get('summary') or item.get('description') or item.get('content_text'))
        name = clean_text(title) or '订阅源'
        summary = summary[:350]
        link = link[:500]
        entries[key] = render(config or {}, 'feed', {
            '订阅源': name[:80], '标题': headline[:160], '摘要': summary, '链接': link,
            '摘要行': f'\n{summary}' if summary else '', '链接行': f'\n{link}' if link else '',
        })
    return list(entries.items())


async def read_feed(session, url, config):
    async with session.get(url) as response:
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            body.extend(chunk)
            if len(body) > MAX_FEED_BYTES:
                raise ValueError('订阅源响应超过 2 MiB')
        return await asyncio.to_thread(feed_entries, bytes(body), str(response.url), config)


class SubscriptionMonitor:
    def __init__(self, config, send_message, send_live):
        self.send_message = send_message
        self.send_live = send_live
        self.config = config
        self.state = {}
        self.status = {}
        self.sources = []
        self.problem = ''
        self.task = None
        self.check_task = None
        self.live_task = None
        self.live_check_task = None
        self.comment_task = None
        self.comment_check_task = None
        self.diary_task = None
        self.diary_check_task = None
        self.diary_test_task = None
        self.diary = DiaryMonitor(config, self.send, self.save_state, self.record_activity)
        self.rule_task = None
        self.rule_monitor = RuleMonitor(config, self.send, lambda: self.state, self.save_state)
        self.comments = CommentMonitor(config, self.send, self.save_state)
        self.stopping = False
        self.session = None

    async def initialize(self):
        if self.stopping or self.task is not None:
            return
        try:
            self.sources = sources_from_config(self.config)
            try:
                rules = normalized_rules(self.config.get('monitor_rules', []), self.config.get('rooms', []))
            except ValueError as error:
                self.problem = str(error)
                rules = []
            self.rule_monitor.initialize(rules)
            self.state_path = StarTools.get_data_dir(PLUGIN_NAME) / 'subscription_state.json'
            self.state = json.loads(self.state_path.read_text(encoding='utf-8')) if self.state_path.exists() else {}
            if not isinstance(self.state, dict):
                raise ValueError('订阅状态文件格式异常')
            target = self.config.get('target_umo', '').strip()
            diary_key = source_key(target, 'diary', TOPIC_ID)
            last_key = source_key(target, 'diary_last', TOPIC_ID)
            if self.state.get(diary_key) and last_key not in self.state:
                previous = from_previous_version(self.state[diary_key], int(time()))
                if previous:
                    self.save_state(last_key, previous)
            if self.state.get(diary_key) and not any(kind == 'diary' for kind, _, _ in self.sources):
                self.save_state(diary_key, None)
                auto_key = source_key(target, 'diary_auto_report', TOPIC_ID)
                if self.state.get(auto_key):
                    self.save_state(auto_key, None)
        except (ValueError, OSError) as error:
            self.problem = f'配置或订阅状态读写失败（{type(error).__name__}）'
            logger.warning('[Jupiter · 订阅] %s', self.problem)
            return
        if self.sources or self.rule_monitor.rules:
            self.task = asyncio.create_task(self.poll())

    def record_activity(self, target, update, *args):
        # Read the latest persisted state on each observation. A manual scan
        # and a scheduled poll can finish in either order.
        key = source_key(target, 'diary_last', TOPIC_ID)
        current = self.state.get(key, {})
        updated = update(current, *args)
        if updated is not current:
            self.save_state(key, updated)

    def diary_last(self, target):
        key = source_key(target, 'diary_last', TOPIC_ID)
        return activity_report(self.state.get(key, {}), int(time()))

    def diary_details(self, target, page):
        return details(self.state.get(source_key(target, 'diary', TOPIC_ID)) or {}, page)

    def stop(self):
        self.stopping = True
        tasks = {self.task, self.check_task, self.live_task, self.live_check_task,
                 self.comment_task, self.comment_check_task, self.diary_task, self.diary_check_task,
                 self.diary_test_task, self.rule_task} - {None, asyncio.current_task()}
        for task in tasks:
            task.cancel()
        if self.session is not None:
            task = asyncio.create_task(self.session.close())
            task.add_done_callback(consume_task)
            tasks.add(task)
        return tasks

    def ensure_running(self):
        if self.stopping or asyncio.current_task().cancelling():
            raise asyncio.CancelledError

    def save_state(self, key, value):
        self.ensure_running()
        updated = {**self.state, key: value}
        temp = self.state_path.with_suffix('.tmp')
        temp.write_text(json.dumps(updated, ensure_ascii=False), encoding='utf-8')
        temp.replace(self.state_path)
        self.state = updated

    async def send(self, target, text):
        self.ensure_running()
        if target != self.config.get('target_umo', '').strip():
            raise RuntimeError('推送目标已改变')
        if isinstance(text, DiaryReport) and text.source == 'auto' and text.page == 1:
            key = source_key(target, 'diary_auto_report', TOPIC_ID)
            cache = {'heading': text.heading, 'entries': text.entries}
            if cache != self.state.get(key):
                self.save_state(key, cache)
        sent = await self.send_message(target, text)
        if not sent:
            raise RuntimeError('AstrBot 找不到绑定会话的适配器')

    async def check(self, session, credential, target, kind, value):
        self.ensure_running()
        key = source_key(target, kind, value)
        previous = self.state.get(key)
        if kind == 'live':
            info = await live.LiveRoom(value, credential=credential).get_room_play_info()
            status = int(info['live_status'])
            if status not in {0, 1, 2}:
                raise ValueError('直播间状态无效')
            current = status == 1
            if previous is not None and previous != current and (current or self.config.get('notify_live_end')):
                self.ensure_running()
                await self.send_live(target, int(info.get('room_id') or value), current)
            if previous != current:
                self.save_state(key, current)
            return

        if kind == 'dynamic':
            entries = dynamic_entries(await user.User(value, credential=credential).get_dynamics_new(), self.config)
            if previous is None:
                self.save_state(key, entries[-1][0] if entries else '0')
                return
            for entry_id, text in entries:
                if int(entry_id) > int(previous):
                    await self.send(target, text)
                    self.save_state(key, entry_id)
                    previous = entry_id
            return

        if kind == 'diary':
            return await self.diary.check(credential, target, key, previous)

        if kind == 'comment':
            await self.comments.check(credential, target, value, key, previous)
            return

        entries = await read_feed(session, value, self.config)
        if previous is None:
            self.save_state(key, [entry_id for entry_id, _ in entries])
            return
        seen = set(previous)
        for entry_id, text in entries:
            if entry_id not in seen:
                await self.send(target, text)
                previous = (previous + [entry_id])[-1000:]
                self.save_state(key, previous)
                seen.add(entry_id)

    def credential(self):
        return Credential(
            sessdata=self.config.get('bili_sessdata') or None,
            buvid3=self.config.get('bili_buvid3') or None,
        )

    def start_diary_test(self, target):
        self.ensure_running()
        if self.diary_test_task and not self.diary_test_task.done():
            return f'已有手帐检测任务，{self.diary.progress}。'
        self.diary.progress = '正在读取话题列表'
        self.diary_test_task = asyncio.create_task(self.run_diary_test(target))
        self.diary_test_task.add_done_callback(consume_task)
        return '已开始检测「嘉心糖的手帐本」。首次检查当前范围，此后只查新手帐和未完成项。重复发送指令可查看进度。'

    async def replay_diary(self, target, page, source):
        if source in {'manual', 'manual_text'}:
            key = source_key(target, 'diary_manual', TOPIC_ID)
            cached = self.state.get(key, {}).get('report')
        elif source in {'auto', 'auto_text'}:
            cached = self.state.get(source_key(target, 'diary_auto_report', TOPIC_ID))
        else:
            return '请使用 /jupiter_diary_result 页码，查看自动汇总时在页码后加 auto。'
        if not cached:
            return '当前会话暂无可重看的手帐汇总。'
        report = DiaryReport(cached['heading'], cached['entries'], source, page)
        await self.send(target, report)

    async def run_diary_test(self, target):
        try:
            key = source_key(target, 'diary_manual', TOPIC_ID)
            scan = dict(self.state.get(key, {}))
            report = await self.diary.test_report(self.credential(), target, scan)
            if isinstance(report, DiaryReport):
                scan['report'] = {'heading': report.heading, 'entries': report.entries}
            # Keep the result and cursor together, including when QQ delivery fails.
            if scan and scan != self.state.get(key):
                self.save_state(key, scan)
        except Exception as error:
            if self.comments.rate_limited(error):
                report = '【手帐检测】B 站限制了话题请求，请稍后再试。'
            else:
                report = f'【手帐检测】未能完整读取话题列表（{type(error).__name__}），请检查网络和登录状态。'
        try:
            await self.send(target, report)
            self.diary.progress = '已发送检测结果'
        except Exception as error:
            self.diary.progress = f'检测结果发送失败（{type(error).__name__}）'
            if isinstance(report, DiaryReport):
                self.diary.progress += '，用 /jupiter_diary_result 重发'
            logger.warning('[Jupiter · 手帐] %s', self.diary.progress)

    async def poll(self):
        credential = self.credential()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            self.session = session
            if self.rule_monitor.rules:
                self.rule_task = asyncio.create_task(self.rule_monitor.poll(session, credential))
                self.rule_task.add_done_callback(consume_task)
            for group in INDEPENDENT_GROUPS:
                if any(kind == group for kind, _, _ in self.sources):
                    task = asyncio.create_task(self.poll_sources(session, credential, group, f'{group}_check_task'))
                    task.add_done_callback(consume_task)
                    setattr(self, f'{group}_task', task)
            try:
                await self.poll_sources(session, credential, 'other', 'check_task')
            finally:
                for task in (self.live_task, self.comment_task, self.diary_task, self.rule_task):
                    if task is not None:
                        task.cancel()

    async def poll_sources(self, session, credential, group, task_attribute):
        sources = [source for source in self.sources
                   if (source[0] if source[0] in INDEPENDENT_GROUPS else 'other') == group]
        if not sources:
            await asyncio.Future()
        backoff = 0
        while not self.stopping:
            target = self.config.get('target_umo', '').strip()
            if not target:
                await asyncio.sleep(3)
                continue
            failed = False
            for kind, value, label in sources:
                check_task = getattr(self, task_attribute)
                while check_task is not None and not check_task.done():
                    await asyncio.sleep(1)
                if self.stopping:
                    return
                check_task = asyncio.create_task(self.check(session, credential, target, kind, value))
                setattr(self, task_attribute, check_task)
                check_task.add_done_callback(consume_task)
                try:
                    # Diary checks can span hundreds of posts, with per-request timeouts.
                    timeout = None if group == 'diary' else CHECK_TIMEOUT
                    done, _ = await asyncio.wait({check_task}, timeout=timeout)
                    if not done:
                        check_task.cancel()
                        raise TimeoutError
                    summary = await check_task
                except asyncio.CancelledError:
                    check_task.cancel()
                    raise
                except Exception as error:
                    failed = True
                    code = getattr(error, 'code', None) or getattr(error, 'status', None)
                    detail = f'{type(error).__name__} {code}' if isinstance(code, int) else type(error).__name__
                    state = f'检查或推送失败（{detail}）'
                    if self.status.get(label) != state:
                        logger.warning('[Jupiter · 订阅] %s %s', label, state)
                    self.status[label] = state
                    if group == 'comment' and self.comments.rate_limited(error):
                        break
                else:
                    self.status[label] = summary or '已检查'
                await asyncio.sleep(1)
            if group == 'live':
                interval = max(5, int(self.config.get('live_interval_seconds', 30)))
            elif group in {'comment', 'diary'}:
                interval = max(MIN_COMMENT_INTERVAL, int(self.config.get(f'{group}_interval_seconds', COMMENT_INTERVAL)))
            else:
                interval = max(60, int(self.config['interval_seconds']))
            backoff = min(300, max(30, backoff * 2)) if failed else 0
            if failed and group in {'comment', 'diary'}:
                interval += backoff
            await asyncio.sleep(max(interval, backoff))

