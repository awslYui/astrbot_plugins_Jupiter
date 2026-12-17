import asyncio
import hashlib
import importlib.util
import json
import logging
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
import bilibili_api
import feedparser


ROOT = Path(__file__).resolve().parents[1]


class Config(dict):
    saves = 0

    def save_config(self):
        self.saves += 1


class Context:
    def __init__(self):
        self.sent = []
        self.forwards = []
        self.client = SimpleNamespace(call_action=AsyncMock(return_value={'user_id': 123456}))
        self.adapter = SimpleNamespace(meta=lambda: SimpleNamespace(name='aiocqhttp'),
                                       get_client=lambda: self.client)
        self.fail = False
        self.registered_web_apis = []

    def register_web_api(self, route, handler, methods, description):
        self.registered_web_apis[:] = [entry for entry in self.registered_web_apis if entry[0] != route]
        self.registered_web_apis.append((route, handler, methods, description))

    def get_platform_inst(self, platform_id):
        return self.adapter

    async def send_message(self, target, chain):
        if self.fail:
            return False
        if chain.chain:
            assert len(chain.chain) == 1
            nodes = chain.chain[0].nodes
            self.forwards.append(nodes)
            self.sent.append((target, '\n'.join(node.content[0].text for node in nodes)))
        else:
            self.sent.append((target, chain.text))
        return True


class Chain:
    def __init__(self, chain=None):
        self.chain = chain or []

    def message(self, text):
        self.text = text
        return self


class Star:
    def __init__(self, context):
        self.context = context


class Event:
    unified_msg_origin = 'qq:GroupMessage:888'

    def plain_result(self, text):
        return text


def decorator(*args):
    return lambda function: function


def load_plugin():
    tools = SimpleNamespace()
    modules = {
        'astrbot.api': SimpleNamespace(AstrBotConfig=Config, logger=logging.getLogger('jupiter-test')),
        'astrbot.api.event': SimpleNamespace(
            AstrMessageEvent=Event, MessageChain=Chain,
            filter=SimpleNamespace(command=decorator, permission_type=decorator, PermissionType=SimpleNamespace(ADMIN=1)),
        ),
        'astrbot.api.message_components': SimpleNamespace(
            Plain=lambda text: SimpleNamespace(text=text), Node=SimpleNamespace, Nodes=SimpleNamespace,
        ),
        'astrbot.api.web': SimpleNamespace(request=SimpleNamespace()),
        'astrbot.api.star': SimpleNamespace(Star=Star, Context=Context, StarTools=tools),
    }
    spec = importlib.util.spec_from_file_location('jupiter_fixture', ROOT / 'main.py', submodule_search_locations=[str(ROOT)])
    plugin = importlib.util.module_from_spec(spec)
    modules['jupiter_fixture'] = plugin
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(plugin)
        subscriptions = sys.modules['jupiter_fixture.subscriptions']
        lifecycle = sys.modules['jupiter_fixture.lifecycle']
        runtime = sys.modules['jupiter_fixture.runtime']
        webui = sys.modules['jupiter_fixture.webui']
        transport = sys.modules['jupiter_fixture.bili_transport']
    return plugin, subscriptions, lifecycle, tools, runtime, webui, transport


PLUGIN, SUBSCRIPTIONS, LIFECYCLE, TOOLS, RUNTIME, WEBUI, TRANSPORT = load_plugin()


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data = Path(self.directory.name) / 'data'

        def data_dir(name):
            path = self.data / 'plugin_data' / name
            path.mkdir(parents=True, exist_ok=True)
            return path

        TOOLS.get_data_dir = data_dir
        schema = json.loads((ROOT / '_conf_schema.json').read_text(encoding='utf-8'))
        self.config = Config({key: field['default'] for key, field in schema.items()})
        self.config['target_umo'] = Event.unified_msg_origin
        self.config['room_names'] = ['123:测试主播']
        self.context = Context()
        self.owner = PLUGIN.Jupiter(self.context, self.config)
        self.plugin = self.owner.runtime
        self.addAsyncCleanup(self.owner.terminate)

    async def pause_polling(self):
        await asyncio.Future()

    async def test_plugin_page_entry_uses_supported_pages_directory(self):
        page = ROOT / 'pages' / '管理面板'
        self.assertTrue((page / 'index.html').is_file())
        self.assertTrue((page / 'app.js').is_file())
        self.assertTrue((page / 'style.css').is_file())

    async def test_single_plugin_and_subscription_only(self):
        stars = [value for value in vars(PLUGIN).values() if isinstance(value, type) and value is not Star and issubclass(value, Star)]
        self.assertEqual(stars, [PLUGIN.Jupiter])
        self.config['bili_uids'] = ['45']
        self.plugin.subscriptions.poll = self.pause_polling
        await self.plugin.initialize()
        task = self.plugin.subscriptions.task
        self.assertIsNotNone(task)
        await self.plugin.initialize()
        self.assertIs(self.plugin.subscriptions.task, task)
        self.assertFalse(self.plugin.tasks)
        replies = [reply async for reply in self.owner.show_status(Event())]
        self.assertIn('45', replies[0])
        self.assertEqual([reply async for reply in self.owner.bind(Event())][0].startswith('Jupiter'), True)
        self.assertTrue(self.config.saves)
        replies = [reply async for reply in self.owner.test(Event())]
        self.assertTrue(replies)
        self.assertEqual(len(self.context.sent), 1)

    async def test_bridge_message_and_shutdown(self):
        self.config.update(rooms=['123:45'], bridge_token='fixture')
        heartbeat = asyncio.Event()

        async def serve(request):
            self.assertEqual(request.query['token'], 'fixture')
            socket = web.WebSocketResponse(protocols=('laplace-event-bridge-role-client',))
            await socket.prepare(request)
            await socket.send_json({'type': 'ping', 'timestamp': 1234})
            pong = await socket.receive_json()
            self.assertEqual(pong['respondingTo'], 1234)
            await socket.send_json([
                {'type': 'message', 'origin': 123, 'uid': 0, 'message': 'unknown UID'},
                {'type': 'message', 'origin': 124, 'uid': 45, 'message': 'other room'},
                {'type': 'message', 'origin': 123, 'uid': 45, 'username': '主播', 'message': '版聊测试'},
            ])
            heartbeat.set()
            async for _ in socket:
                pass
            return socket

        app = web.Application()
        app.router.add_get('/', serve)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        self.config['bridge_url'] = f'ws://127.0.0.1:{runner.addresses[0][1]}/'
        await self.plugin.initialize()
        await asyncio.wait_for(heartbeat.wait(), timeout=1)
        for _ in range(40):
            if self.context.sent:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(len(self.context.sent), 1)
        self.assertIn('版聊测试', self.context.sent[0][1])
        await self.plugin.terminate()
        self.assertTrue(self.plugin.bridge_session.closed)
        self.assertTrue(all(task.done() for task in self.plugin.tasks))

    async def test_watched_user_is_independent_of_room_owner_and_notification_has_no_link(self):
        self.plugin.rooms = RUNTIME.room_config(['22637261', '123'], ['672328094'])
        self.plugin.room_names = {123: '另一位主播'}
        self.plugin.tasks.add(asyncio.create_task(self.plugin.deliver()))
        self.plugin.handle_event(123, 'DANMU_MSG', {'info': [[], '房间主播的弹幕', [45, '房间主播']]})
        self.plugin.handle_event(123, 'DANMU_MSG', {'info': [[], '测试', [672328094, '嘉然']]})
        self.plugin.handle_event(999, 'DANMU_MSG', {'info': [[], '未监听房间', [672328094, '嘉然']]})
        async with asyncio.timeout(1):
            while not self.context.sent:
                await asyncio.sleep(0.01)
        self.assertEqual(self.context.sent, [(Event.unified_msg_origin, '【另一位主播直播间】嘉然：测试')])
        self.assertEqual(self.plugin.received[123], 2)
        self.assertEqual(self.plugin.matched[123], 1)
        self.assertEqual(self.plugin.sent[123], 1)

    async def test_custom_prefix_fixed_text_placeholders_and_empty(self):
        self.plugin.room_names[123] = '测试主播'
        self.config['danmaku_prefix'] = '「{主播名} / {房间号}」'
        self.assertEqual(await self.plugin.room_prefix(123), '「测试主播 / 123」')
        self.config['danmaku_prefix'] = '【自定义通知】'
        self.assertEqual(await self.plugin.room_prefix(999), '【自定义通知】')
        self.config['danmaku_prefix'] = ''
        self.assertEqual(await self.plugin.room_prefix(999), '')
        self.assertIsNone(self.plugin.metadata_session)

    async def test_followed_room_entry_checks_action_uid_and_event_time(self):
        self.config.update(notify_room_entry=True, danmaku_prefix='')
        self.plugin.rooms = RUNTIME.room_config(['123'], ['45'])
        self.plugin.tasks.add(asyncio.create_task(self.plugin.deliver()))
        unix_seconds = 1796815994
        data = {'msg_type': 1, 'uid': 45, 'uname': '测试用户', 'timestamp': unix_seconds}
        self.plugin.handle_event(123, 'INTERACT_WORD', {'data': {**data, 'msg_type': 2}})
        self.plugin.handle_event(123, 'INTERACT_WORD_V2', {'data': {'pb_decoded': {**data, 'uid': 0}}})
        self.plugin.handle_event(456, 'INTERACT_WORD', {'data': data})
        self.plugin.handle_event(123, 'INTERACT_WORD_V2', {'data': {'pb_decoded': data}})
        async with asyncio.timeout(1):
            while not self.context.sent:
                await asyncio.sleep(0.01)
        expected = '测试用户 进入直播间\n时间：2026-12-09 19:33:14'
        self.assertEqual(self.context.sent, [(Event.unified_msg_origin, expected)])
        bridge = {'type': 'interaction', 'uid': 45, 'username': '测试用户',
                  'action': 1, 'timestampNormalized': unix_seconds * 1000}
        key, fields = RUNTIME.notification_event('interaction', bridge, {45}, self.config)
        self.assertEqual(await self.plugin.render_room_message(123, key, fields), expected)
        self.assertIsNone(RUNTIME.notification_event('interaction', bridge, {45}, {}))

    async def test_saved_message_templates_render_through_delivery_and_can_reset(self):
        response = await self.web_save({'message_templates': {
            'danmaku': '房间 {房间号} · {用户名}\n{正文}',
            'room_entry': '{未知变量}',
        }})
        self.assertEqual(response['status'], 'error')
        self.assertEqual(self.config.get('message_templates'), {})
        response = await self.web_save({'danmaku_prefix': '测试直播 ', 'message_templates': {
            'danmaku': '房间 {房间号} · {用户名}\n{正文}',
        }})
        self.assertEqual(response['status'], 'ok')
        runtime = self.owner.runtime
        runtime.rooms = RUNTIME.room_config(['123'], ['45'])
        runtime.tasks.add(asyncio.create_task(runtime.deliver()))
        runtime.handle_event(123, 'message', {'uid': 45, 'username': '示例用户', 'message': '测试 {房间号}'})
        async with asyncio.timeout(1):
            while not self.context.sent:
                await asyncio.sleep(0.01)
        self.assertEqual(self.context.sent[0][1], '房间 123 · 示例用户\n测试 {房间号}')
        self.assertIsNone(runtime.metadata_session)
        response = await self.web_save({'message_templates': {'danmaku': ''}})
        self.assertEqual(response['status'], 'ok')
        self.assertEqual(response['data']['settings']['message_templates'], {})
        text = await self.owner.runtime.render_room_message(
            123, 'danmaku', {'用户名': '示例用户', 'UID': '45', '正文': '测试'})
        self.assertEqual(text, '测试直播示例用户：测试')

    async def test_room_rule_baseline_threshold_and_title_refresh(self):
        self.config['monitor_rules'] = [{
            'id': 'meta1', 'kind': 'room', 'name': '嘉然房间', 'target': '22637261',
            'fields': ['title', 'attention'], 'delta': 10, 'interval': 120,
            'template': '{字段} {旧值} → {新值}',
        }]
        self.plugin.subscriptions.poll = self.pause_polling
        await self.owner.initialize()
        monitor = self.plugin.subscriptions.rule_monitor
        rule = monitor.rules[0]
        join = 'https://live.bilibili.com/22637261'
        fetch = AsyncMock(side_effect=[
            ({'title': '旧标题', 'attention': 100}, join),
            ({'title': '新标题', 'attention': 105}, join),
            ({'title': '新标题', 'attention': 111}, join),
            ({'title': '新标题', 'attention': 111}, join),
        ])
        with patch.dict(monitor.check.__func__.__globals__, fetch_snapshot=fetch):
            await monitor.check(None, None, Event.unified_msg_origin, rule)
            self.assertFalse(self.context.sent)
            self.plugin.subscriptions.state = json.loads(self.plugin.subscriptions.state_path.read_text(encoding='utf-8'))
            for _ in range(3):
                await monitor.check(None, None, Event.unified_msg_origin, rule)
        self.assertEqual([message for _, message in self.context.sent], ['标题 旧标题 → 新标题', '房间关注数 100 → 111'])
        self.plugin.rooms[22637261] = set()
        monitor.next_due['meta1'] = float('inf')
        self.plugin.handle_event(22637261, 'room-name-update', {})
        self.assertTrue(monitor.wakeup.is_set())
        self.assertLess(monitor.next_due['meta1'], float('inf'))

    async def test_event_rules_filter_room_uid_keyword_and_cooldown(self):
        self.config.update(rooms=['123', '456'], extra_uids=['45'])
        rules = [{
            'id': 'danmu1', 'name': '关键词', 'kind': 'event', 'target': '123',
            'event': 'danmaku', 'scope': 'custom', 'uids': ['99'], 'keyword': 'hello',
            'cooldown': 30, 'template': '{用户名}：{正文}',
        }]
        invalid = await self.web_save({'monitor_rules': [{**rules[0], 'target': '789'}]})
        self.assertEqual(invalid['status'], 'error')
        with patch.object(RUNTIME.MonitorRuntime, 'watch_room', self.standby_room):
            response = await self.web_save({'monitor_rules': rules})
        self.assertEqual(response['status'], 'ok')
        runtime = self.owner.runtime
        matching = {'uid': 99, 'username': '测试用户', 'message': 'Hello there'}
        runtime.handle_event(456, 'message', matching)
        runtime.handle_event(123, 'message', {**matching, 'uid': 0})
        runtime.handle_event(123, 'message', {**matching, 'message': '不匹配'})
        runtime.handle_event(123, 'message', matching)
        runtime.handle_event(123, 'message', matching)
        async with asyncio.timeout(1):
            while not self.context.sent:
                await asyncio.sleep(0.01)
        self.assertEqual([message for _, message in self.context.sent], ['测试用户：Hello there'])
        self.assertTrue(runtime.outbox.empty())
        self.assertEqual(runtime.rule_status['danmu1'], '已发送')

    async def standby_room(self, room):
        await asyncio.Future()

    async def test_comment_changes_baseline_deduplication_and_retry(self):
        self.config.update(extra_uids=['45'], notify_own_comments=True, notify_pinned_comments=True)
        monitor = self.plugin.subscriptions
        monitor.poll = self.pause_polling
        await self.plugin.initialize()
        self.assertIn(('comment', 45, '作品评论 UID 45'), monitor.sources)
        comments = SUBSCRIPTIONS.CommentMonitor.check.__globals__
        published = 1796815000
        old = {'rpid': 101, 'mid': 45, 'ctime': published,
               'member': {'uname': '作者'}, 'content': {'message': '旧评论'}}
        new = {**old, 'rpid': 103, 'ctime': published + 100, 'content': {'message': '本人留言'}}
        replacement = {**old, 'rpid': 104, 'mid': 99,
                       'member': {'uname': '观众'}, 'content': {'message': '被作者置顶'}}
        account = SimpleNamespace(
            get_dynamics_new=AsyncMock(return_value={'items': [{
                'id_str': '222', 'basic': {'comment_type': 17, 'rid_str': '333'},
                'modules': {'module_author': {'mid': 45, 'name': '作者', 'pub_ts': published}},
            }]}),
            get_videos=AsyncMock(return_value={'list': {'vlist': [
                {'aid': 444, 'mid': 45, 'author': '作者', 'created': published},
            ]}}),
        )
        pages = {
            333: {'replies': [old], 'upper': {'top': old}},
            444: {'replies': [], 'top': None},
        }

        async def read(oid, kind, **kwargs):
            self.assertEqual(kind.value, 17 if oid == 333 else 1)
            return pages[oid]

        async def check():
            await monitor.check(None, None, Event.unified_msg_origin, 'comment', 45)

        original_sleep = asyncio.sleep
        with (patch.object(comments['user'], 'User', return_value=account),
              patch.object(comments['comment'], 'get_comments', side_effect=read),
              patch.object(SUBSCRIPTIONS.asyncio, 'sleep', lambda _: original_sleep(0)),
              patch.dict(comments, time=lambda: published + 10)):
            await check()
            self.assertFalse(self.context.sent)
            self.config['message_templates'] = {
                'pinned': '【{动作}】{评论者}：{正文}\n{链接}',
                'comment': '【本人】{评论者}：{正文}',
            }
            pages[333] = {'replies': [new, old], 'upper': {'top': replacement}}
            self.context.fail = True
            with self.assertRaises(RuntimeError):
                await check()
            self.context.fail = False
            with patch.dict(comments, time=lambda: published + 200):
                await check()
                self.assertIn('更换了置顶评论', self.context.sent[0][1])
                self.assertIn('观众：被作者置顶', self.context.sent[0][1])
                self.assertTrue(self.context.sent[0][1].endswith('https://t.bilibili.com/222'))
                self.assertEqual(self.context.sent[1][1], '【本人】作者：本人留言')
                self.assertEqual(len(self.context.sent), 2)
                monitor.state = json.loads(monitor.state_path.read_text(encoding='utf-8'))
                pages[333] = {'replies': []}
                with self.assertRaises(ValueError):
                    await check()
                self.assertEqual(len(self.context.sent), 2)
                pages[333] = {'replies': [new], 'upper': {'top': None}}
                await check()
                self.assertIn('置顶评论已移除', self.context.sent[-1][1])
                await check()
                self.assertEqual(len(self.context.sent), 3)

    async def test_room_name_fetch_is_cached_and_session_is_closed(self):
        import aiohttp
        calls = []

        async def serve(request):
            calls.append(dict(request.query))
            if request.query.get('room_id') == '555':
                return web.json_response({'code': -352, 'data': None})
            data = {'uid': 672328094} if 'room_id' in request.query else {'info': {'uname': '嘉然'}}
            return web.json_response({'code': 0, 'data': data})

        app = web.Application()
        app.router.add_get('/', serve)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        session = aiohttp.ClientSession()
        self.plugin.metadata_session = session
        original_get = session.get
        with patch.object(session, 'get', lambda url, **kwargs: original_get(f'http://127.0.0.1:{runner.addresses[0][1]}/', **kwargs)):
            self.assertEqual(await self.plugin.room_prefix(22637261), '【嘉然直播间】')
            self.assertEqual(await self.plugin.room_prefix(22637261), '【嘉然直播间】')
            self.assertEqual(await self.plugin.room_prefix(555), '【房间555直播间】')
            self.assertEqual(await self.plugin.room_prefix(555), '【房间555直播间】')
        self.assertEqual(calls, [{'room_id': '22637261'}, {'uid': '672328094'}, {'room_id': '555'}])
        await self.plugin.terminate()
        self.assertTrue(session.closed)

    async def test_legacy_room_targets_are_migrated_to_global_watch_list_once(self):
        self.config.update(rooms=['123:45', '456:46'], extra_uids=['999'])

        async def watch(room):
            await asyncio.Future()

        self.plugin.watch_room = watch
        await self.plugin.initialize()
        self.assertEqual(self.config['rooms'], ['123', '456'])
        self.assertEqual(self.config['extra_uids'], ['999', '45', '46'])
        self.assertEqual(self.plugin.rooms, {123: {999, 45, 46}, 456: {999, 45, 46}})
        await self.plugin.initialize()
        self.assertEqual(self.config.saves, 1)

    async def test_fast_live_polling_continues_while_feed_is_slow_and_stops_cleanly(self):
        self.config.update(bili_rooms=['123'], feed_urls=['https://example.com/feed'], live_interval_seconds=5)
        checked_twice = asyncio.Event()
        counts = {'live': 0, 'feed': 0}
        delays = []
        original_sleep = asyncio.sleep

        async def check(session, credential, target, kind, value):
            counts[kind] += 1
            if kind == 'feed':
                await asyncio.Future()
            if counts['live'] >= 2:
                checked_twice.set()

        async def fast_sleep(delay):
            delays.append(delay)
            await original_sleep(0.001)

        with patch.object(self.plugin.subscriptions, 'check', check), patch.object(SUBSCRIPTIONS.asyncio, 'sleep', fast_sleep):
            await self.plugin.initialize()
            await asyncio.wait_for(checked_twice.wait(), timeout=1)
            self.assertEqual(counts['feed'], 1)
            self.assertIn(5, delays)
            await asyncio.wait_for(self.plugin.terminate(), timeout=1)
        monitor = self.plugin.subscriptions
        self.assertTrue(all(task.done() for task in (monitor.task, monitor.live_task, monitor.check_task, monitor.live_check_task)))

    async def test_dynamic_baseline_retry_and_restart(self):
        self.config['bili_uids'] = ['45']
        self.plugin.subscriptions.poll = self.pause_polling
        await self.plugin.initialize()
        monitor = self.plugin.subscriptions

        class User:
            items = []

            def __init__(self, *args, **kwargs):
                pass

            async def get_dynamics_new(self):
                return {'items': self.items}

        with patch.object(SUBSCRIPTIONS.user, 'User', User):
            User.items = [{'id_str': '10'}]
            await monitor.check(None, None, Event.unified_msg_origin, 'dynamic', 45)
            self.assertFalse(self.context.sent)
            User.items = [{'id_str': '11'}, {'id_str': '9'}, {'id_str': '10'}]
            self.context.fail = True
            with self.assertRaises(RuntimeError):
                await monitor.check(None, None, Event.unified_msg_origin, 'dynamic', 45)
            self.context.fail = False
            await monitor.check(None, None, Event.unified_msg_origin, 'dynamic', 45)
            self.assertEqual(len(self.context.sent), 1)
            self.assertIn('/11', self.context.sent[0][1])
            monitor.state = json.loads(monitor.state_path.read_text(encoding='utf-8'))
            await monitor.check(None, None, Event.unified_msg_origin, 'dynamic', 45)
            self.assertEqual(len(self.context.sent), 1)

    async def test_live_notifications_from_both_sources_are_combined(self):
        self.config['bili_rooms'] = ['123']
        self.plugin.subscriptions.poll = self.pause_polling
        await self.plugin.initialize()
        monitor = self.plugin.subscriptions

        class Room:
            status = 0

            def __init__(self, *args, **kwargs):
                pass

            async def get_room_play_info(self):
                return {'live_status': self.status, 'room_id': 123}

        with patch.object(SUBSCRIPTIONS.live, 'LiveRoom', Room):
            await monitor.check(None, None, Event.unified_msg_origin, 'live', 123)
            Room.status = 1
            await asyncio.gather(
                monitor.check(None, None, Event.unified_msg_origin, 'live', 123),
                self.plugin.announce_live(Event.unified_msg_origin, 123, True),
            )
        self.assertEqual(len(self.context.sent), 1)
        self.plugin.room_aliases[12] = 123
        await self.plugin.announce_live(Event.unified_msg_origin, 12, True)
        self.assertEqual(len(self.context.sent), 1)
        self.assertEqual(self.context.sent[0][1], '【测试主播直播间】开播了')
        self.config['notify_live_end'] = True
        Room.status = 0
        with patch.object(SUBSCRIPTIONS.live, 'LiveRoom', Room):
            await monitor.check(None, None, Event.unified_msg_origin, 'live', 123)
        self.assertEqual(self.context.sent[-1][1], '【测试主播直播间】下播了')
        self.assertEqual(len(self.context.sent), 2)

    async def test_rss_baseline_and_new_entry(self):
        self.config['feed_urls'] = ['https://example.com/feed']
        self.plugin.subscriptions.poll = self.pause_polling
        await self.plugin.initialize()
        monitor = self.plugin.subscriptions
        entries = SUBSCRIPTIONS.feed_entries(b'<rss version="2.0"><channel><title>Feed</title><item><guid>1</guid><title>old</title></item></channel></rss>', 'https://example.com/feed')

        async def fetch(*args):
            return entries

        with patch.object(SUBSCRIPTIONS, 'read_feed', fetch):
            await monitor.check(None, None, Event.unified_msg_origin, 'feed', self.config['feed_urls'][0])
            entries.append(('second', 'new RSS item'))
            await monitor.check(None, None, Event.unified_msg_origin, 'feed', self.config['feed_urls'][0])
            await monitor.check(None, None, Event.unified_msg_origin, 'feed', self.config['feed_urls'][0])
        self.assertEqual(self.context.sent, [(Event.unified_msg_origin, 'new RSS item')])

    async def test_legacy_config_and_state_migration(self):
        legacy_dir = self.data / 'config'
        legacy_dir.mkdir(parents=True)
        legacy_path = legacy_dir / 'astrbot_plugins_EoP_config.json'
        legacy_path.write_text(json.dumps({
            'bili_uids': ['45'], 'bili_rooms': ['123'], 'feed_urls': [],
            'target_umo': 'qq:GroupMessage:999', 'bili_sessdata': 'fixture-secret',
        }), encoding='utf-8')
        state_dir = TOOLS.get_data_dir('astrbot_plugin_eop')
        key = hashlib.sha256(json.dumps([Event.unified_msg_origin, 'dynamic', 45]).encode()).hexdigest()
        state = {key: '10'}
        (state_dir / 'subscription_state.json').write_text(json.dumps(state), encoding='utf-8')
        self.plugin.subscriptions.poll = self.pause_polling
        await self.plugin.initialize()
        self.assertEqual(self.config['bili_uids'], ['45'])
        self.assertEqual(self.config['target_umo'], Event.unified_msg_origin)
        self.assertEqual(self.config['bili_sessdata'], 'fixture-secret')
        self.assertEqual(self.plugin.subscriptions.state, state)
        self.assertTrue(self.config['legacy_eop_imported'])
        self.assertEqual(json.loads(legacy_path.read_text())['target_umo'], 'qq:GroupMessage:999')
        await self.plugin.terminate()
        restarted = RUNTIME.MonitorRuntime(self.context, self.config)
        restarted.subscriptions.poll = self.pause_polling
        try:
            await restarted.initialize()
            self.assertEqual(restarted.subscriptions.state, state)
            self.assertEqual(self.config.saves, 1)
        finally:
            await restarted.terminate()

    async def test_invalid_subscription_config_still_allows_realtime(self):
        self.config.update(rooms=['123:45'], bili_uids=['bad'])

        async def watch(room):
            await asyncio.Future()

        self.plugin.watch_room = watch
        await self.plugin.initialize()
        self.assertTrue(self.plugin.subscriptions.problem)
        self.assertEqual(len(self.plugin.tasks), 2)

    async def test_invalid_realtime_config_still_allows_subscriptions(self):
        self.config.update(rooms=['bad'], bili_uids=['45'])
        self.plugin.subscriptions.poll = self.pause_polling
        await self.plugin.initialize()
        self.assertTrue(self.plugin.errors)
        self.assertIsNotNone(self.plugin.subscriptions.task)

    async def test_shutdown_deadline_covers_both_workers(self):
        release = asyncio.Event()

        async def stubborn():
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass

        tasks = [asyncio.create_task(stubborn()) for _ in range(3)]
        self.plugin.tasks.add(tasks[0])
        self.plugin.subscriptions.task = tasks[1]
        self.plugin.subscriptions.check_task = tasks[2]
        await asyncio.sleep(0)
        try:
            with patch.object(LIFECYCLE, 'SHUTDOWN_TIMEOUT', 0.03):
                await asyncio.wait_for(self.plugin.terminate(), timeout=0.2)
            with self.assertRaises(asyncio.CancelledError):
                await self.plugin.send_notification(Event.unified_msg_origin, 'stale')
            with self.assertRaises(asyncio.CancelledError):
                self.plugin.subscriptions.save_state('stale', True)
        finally:
            release.set()
            await asyncio.gather(*tasks)

    async def test_repeated_reload_cleans_all_workers(self):
        class Client:
            def __init__(self, *args, **kwargs):
                self._LiveDanmaku__tasks = []
                self._AsyncEvent__tasks = set()
                self._LiveDanmaku__client = self
                self._LiveDanmaku__ws = 1
                self.closed = False

            def add_event_listener(self, *args):
                pass

            def remove_all_event_listener(self):
                pass

            async def connect(self):
                self._LiveDanmaku__tasks.append(asyncio.create_task(asyncio.sleep(100)))
                await asyncio.Future()

            async def ws_close(self, socket):
                self.closed = True

        for _ in range(20):
            config = Config(self.config, rooms=['123:45'], bili_uids=['45'])
            plugin = RUNTIME.MonitorRuntime(self.context, config)
            plugin.subscriptions.poll = self.pause_polling
            with patch.object(RUNTIME, 'create_danmaku', Client):
                await plugin.initialize()
                await asyncio.sleep(0)
                client = plugin.clients[123]
                children = list(client._LiveDanmaku__tasks)
                await asyncio.wait_for(plugin.terminate(), timeout=0.3)
                await plugin.terminate()
                self.assertTrue(client.closed)
                self.assertTrue(plugin.subscriptions.task.done())
                self.assertTrue(all(task.done() for task in children))
                self.assertTrue(all(task.done() for task in plugin.tasks | plugin.cleanup_tasks))

    async def test_webui_routes_follow_plugin_lifetime(self):
        await self.owner.initialize()
        self.assertEqual(len(self.context.registered_web_apis), 3)
        await self.owner.initialize()
        self.assertEqual(len(self.context.registered_web_apis), 3)
        replacement = PLUGIN.Jupiter(self.context, self.config)
        try:
            await replacement.initialize()
            self.owner.webui.unregister()
            self.assertEqual(len(self.context.registered_web_apis), 3)
            self.assertTrue(all(getattr(entry[1], '__self__') is replacement.webui for entry in self.context.registered_web_apis))
        finally:
            await replacement.terminate()
        self.assertFalse(self.context.registered_web_apis)

    async def web_save(self, settings, expected_revision=None):
        async def body():
            return {'revision': expected_revision or WEBUI.revision(self.config), 'settings': settings}

        with patch.object(WEBUI.request, 'json', body, create=True):
            return await self.owner.webui.save()

    async def test_webui_state_masks_secrets(self):
        self.config.update(bili_sessdata='private-cookie', bridge_token='private-token')
        response = await self.owner.webui.state()
        text = json.dumps(response)
        self.assertNotIn('private-cookie', text)
        self.assertNotIn('private-token', text)
        self.assertTrue(response['data']['secrets_configured']['bili_sessdata'])

    async def test_webui_save_keeps_old_runtime_stopped(self):
        self.config['bili_sessdata'] = 'private-cookie'
        await self.owner.initialize()
        old = self.owner.runtime
        response = await self.web_save({'interval_seconds': 180, 'bili_uids': ['45']})
        self.assertEqual(response['status'], 'ok')
        self.assertEqual(self.config['interval_seconds'], 180)
        self.assertEqual(self.config['bili_sessdata'], 'private-cookie')
        self.assertTrue(old.stopping)
        self.assertIsNot(self.owner.runtime, old)
        self.assertFalse(self.owner.runtime.stopping)
        with self.assertRaises(asyncio.CancelledError):
            await old.send_notification(Event.unified_msg_origin, 'late notification')
        self.assertTrue(self.owner.runtime.subscriptions.task)

    async def test_webui_rejects_invalid_and_stale_settings(self):
        await self.owner.initialize()
        before = dict(self.config)
        old = self.owner.runtime
        for settings in ({'rooms': ['bad']}, {'rooms': ['123', '0123']}, {'extra_uids': ['0']}, {'interval_seconds': 1}, {'live_interval_seconds': 4}, {'room_names': ['123:']}, {'danmaku_prefix': 'a\nb'}, {'gift_min_yuan': -1}, {'legacy_eop_imported': True}):
            response = await self.web_save(settings)
            self.assertEqual(response['status'], 'error')
            self.assertEqual(dict(self.config), before)
            self.assertIs(self.owner.runtime, old)
            self.assertFalse(old.stopping)
        response = await self.web_save({'interval_seconds': 180}, expected_revision='stale')
        self.assertEqual(response['status'], 'error')

    async def test_webui_clear_secret_and_storage_failure(self):
        self.config['bili_sessdata'] = 'private-cookie'
        response = await self.web_save({'bili_sessdata': None})
        self.assertEqual(response['status'], 'ok')
        self.assertEqual(self.config['bili_sessdata'], '')
        old = self.owner.runtime
        with patch.object(self.config, 'save_config', side_effect=OSError):
            response = await self.web_save({'interval_seconds': 180})
        self.assertEqual(response['status'], 'error')
        self.assertEqual(self.config['interval_seconds'], 120)
        self.assertIs(self.owner.runtime, old)
        self.assertFalse(old.stopping)

    async def test_webui_send_uses_saved_target(self):
        result = await self.owner.webui.test()
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(self.context.sent[0][0], Event.unified_msg_origin)
        self.context.fail = True
        result = await self.owner.webui.test()
        self.assertEqual(result['status'], 'error')


if __name__ == '__main__':
    unittest.main()
