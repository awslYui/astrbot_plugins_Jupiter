import asyncio
import json
from time import monotonic, time
from weakref import WeakSet

import aiohttp
from astrbot.api import logger
from astrbot.api.event import MessageChain
from bilibili_api import Credential
from yarl import URL

from .lifecycle import consume_task, finish_tasks
from .bili_transport import create_danmaku
from .migration import import_legacy_eop
from .subscriptions import SubscriptionMonitor
from .diary_report import DiaryReport
from .activity_time import event_time
from .templates import DEFAULT_PREFIX, TOKEN, configured_template, render, substitute
from .monitor_rules import DEFAULTS as RULE_DEFAULTS, EVENTS, ROOM_CHANGE_EVENTS, normalized_rules, rule_message
from .live_signals import live_signal


def positive_id(value):
    if isinstance(value, bool):
        return None
    value = str(value).strip()
    return (int(value) or None) if len(value) <= 20 and value.isascii() and value.isdecimal() else None


def tracking_settings(lines, extra_uids):
    watched = []
    for value in extra_uids:
        uid = positive_id(value)
        if uid is None:
            raise ValueError('关注 UID 需要填写正整数')
        if str(uid) not in watched:
            watched.append(str(uid))
    rooms = []
    for line in lines:
        room, separator, legacy_uid = str(line).partition(':')
        room_id = positive_id(room)
        if room_id is None or (separator and positive_id(legacy_uid) is None):
            raise ValueError('监听房间需要填写正整数房间号')
        if str(room_id) in rooms:
            raise ValueError(f'直播间 {room_id} 重复配置')
        rooms.append(str(room_id))
        # Preserve old targets by moving them to the independent, shared list.
        if separator and str(positive_id(legacy_uid)) not in watched:
            watched.append(str(positive_id(legacy_uid)))
    return rooms, watched


def room_config(lines, extra_uids):
    rooms, watched = tracking_settings(lines, extra_uids)
    return {int(room): {int(uid) for uid in watched} for room in rooms}


def room_name_config(lines):
    names = {}
    for line in lines:
        room, separator, name = str(line).partition(':')
        room_id = positive_id(room)
        if room_id is None or not separator or not name.strip() or len(name.strip()) > 80:
            raise ValueError('通知名称应填写 房间号:名称，名称为 1～80 个字符')
        if room_id in names:
            raise ValueError(f'直播间 {room_id} 的通知名称重复配置')
        names[room_id] = ' '.join(name.split())
    return names


def notification_event(kind, raw, watched, options):
    if kind in {'INTERACT_WORD', 'INTERACT_WORD_V2', 'interaction'}:
        if not options.get('notify_room_entry'):
            return None
        if kind == 'interaction':
            data = raw
            action, name, stamp = data.get('action'), data.get('username'), data.get('timestampNormalized')
        else:
            data = raw.get('data')
            if isinstance(data, dict) and kind == 'INTERACT_WORD_V2':
                data = data.get('pb_decoded')
            if not isinstance(data, dict):
                return None
            action, name, stamp = data.get('msg_type'), data.get('uname'), data.get('timestamp')
        uid = positive_id(data.get('uid'))
        if not isinstance(action, bool) and str(action) == '1' and (watched is None or uid in watched):
            name = name.strip()[:80] if isinstance(name, str) and name.strip() else str(uid or '观众')
            return 'room_entry', {'用户名': name, 'UID': uid or 0, '时间': event_time(stamp, time())}
        return None
    if kind == 'DANMU_MSG':
        info = raw.get('info', [])
        if isinstance(info, list) and len(info) >= 3 and isinstance(info[2], list) and len(info[2]) >= 2:
            uid, name = info[2][:2]
            if (watched is None or positive_id(uid) in watched) and isinstance(info[1], str) and info[1].strip():
                header = info[0]
                stamp = header[4] if isinstance(header, list) and len(header) > 4 else None
                return 'danmaku', {'用户名': str(name)[:100], 'UID': uid, '正文': info[1][:700],
                                  '时间': event_time(stamp, time())}
    if kind == 'message' and (watched is None or positive_id(raw.get('uid')) in watched):
        if isinstance(raw.get('message'), str) and raw['message'].strip():
            return 'danmaku', {'用户名': str(raw.get('username') or raw.get('uid') or '观众')[:100], 'UID': raw.get('uid', 0),
                              '正文': raw['message'][:700], '时间': event_time(raw.get('timestampNormalized'), time())}
    if kind in {'LIVE', 'live-start', 'PREPARING', 'live-end'} and options.get('notify_stream'):
        return ('live_start' if kind in {'LIVE', 'live-start'} else 'live_end'), {}
    data = raw.get('data') if kind.isupper() else raw
    if not isinstance(data, dict):
        return None
    if kind in {'SUPER_CHAT_MESSAGE', 'superchat', 'super-chat'} and options.get('notify_superchat'):
        name = (data.get('user_info') or {}).get('uname') or data.get('username') or '观众'
        return 'superchat', {'用户名': str(name)[:100], '正文': str(data.get('message', ''))[:700],
                            '时间': event_time(data.get('timestampNormalized') or data.get('start_time'), time())}
    threshold = max(0.0, float(options.get('gift_min_yuan', 0)))
    if kind == 'SEND_GIFT' and threshold and data.get('coin_type') == 'gold':
        total = data.get('total_coin')
        if isinstance(total, (int, float)) and total >= 1000 * threshold:
            return 'gift', {'用户名': str(data.get('uname', '观众'))[:100], '礼物名': str(data.get('giftName', '礼物'))[:100],
                            '数量': data.get('num', 1), '金额': f'{total / 1000:g}',
                            '时间': event_time(data.get('timestamp'), time())}
    if kind == 'gift' and threshold and data.get('coinType') == 'gold':
        total = data.get('priceNormalized')
        if isinstance(total, (int, float)) and total >= threshold:
            return 'gift', {'用户名': str(data.get('username', '观众'))[:100], '礼物名': str(data.get('giftName', '礼物'))[:100],
                            '数量': data.get('giftAmount', 1), '金额': f'{total:g}',
                            '时间': event_time(data.get('timestampNormalized'), time())}
    return None


class MonitorRuntime:
    def __init__(self, context, config):
        self.context = context
        self.config = config
        self.rule_error = ''
        self.event_rules = []
        self.rule_status = {}
        self.rule_last_sent = {}
        self.tasks = set()
        self.cleanup_tasks = set()
        self.closed_clients = WeakSet()
        self.bridge_session = None
        self.clients = {}
        self.rooms = {}
        self.status = {}
        self.received = {}
        self.matched = {}
        self.sent = {}
        self.room_names = {}
        self.name_retry_at = {}
        self.metadata_session = None
        self.errors = ''
        self.stopping = False
        self.initialized = False
        self.migration_status = ''
        self.live_states = {}
        self.room_aliases = {}
        self.live_lock = asyncio.Lock()
        self.outbox = asyncio.Queue(maxsize=100)
        self.subscriptions = SubscriptionMonitor(config, self.send_notification, self.announce_live)

    async def initialize(self):
        if self.stopping or self.initialized:
            return
        self.initialized = True
        try:
            self.migration_status = import_legacy_eop(self.config)
        except (ValueError, OSError) as error:
            self.migration_status = f'旧 EoP 设置导入失败（{type(error).__name__}），请检查 WebUI 配置'
            logger.warning('[Jupiter] %s', self.migration_status)
        try:
            rooms, watched = tracking_settings(self.config['rooms'], self.config['extra_uids'])
            if rooms != self.config['rooms'] or watched != self.config['extra_uids']:
                previous = dict(self.config)
                self.config.update(rooms=rooms, extra_uids=watched)
                try:
                    self.config.save_config()
                except Exception:
                    self.config.clear()
                    self.config.update(previous)
                    raise
                self.migration_status = '\n'.join(filter(None, (self.migration_status, '已将旧房间绑定的 UID 合并到独立关注列表，请按需编辑')))
            self.room_names = room_name_config(self.config.get('room_names', []))
            self.rooms = room_config(self.config['rooms'], self.config['extra_uids'])
            bridge = URL(self.config.get('bridge_url', '').strip())
            if bridge and (bridge.scheme not in {'ws', 'wss'} or not bridge.host):
                raise ValueError('Event Bridge 地址应为 ws:// 或 wss:// 开头的完整地址')
        except (ValueError, OSError) as error:
            self.errors = str(error)
            logger.warning('[Jupiter] %s', self.errors)
        try:
            rules = normalized_rules(self.config.get('monitor_rules', []), self.config.get('rooms', []))
            self.event_rules = [rule for rule in rules if rule['enabled'] and rule['kind'] == 'event']
        except ValueError as error:
            self.rule_error = str(error)
        await self.subscriptions.initialize()
        if self.errors:
            return
        if not self.rooms:
            return
        self.tasks.add(asyncio.create_task(self.deliver()))
        if bridge:
            self.tasks.add(asyncio.create_task(self.watch_bridge(bridge)))
        else:
            logger.info('[Jupiter] 实时弹幕使用插件独立的 aiohttp WebSocket 连接')
            self.tasks.update(asyncio.create_task(self.watch_room(room)) for room in self.rooms)

    async def terminate(self):
        self.stopping = True
        subscription_tasks = self.subscriptions.stop()
        for client in list(self.clients.values()):
            self.stop_client(client)
        for task in self.tasks:
            if task is not asyncio.current_task():
                task.cancel()
        if self.bridge_session is not None:
            task = asyncio.create_task(self.bridge_session.close())
            self.cleanup_tasks.add(task)
            task.add_done_callback(consume_task)
        if self.metadata_session is not None:
            task = asyncio.create_task(self.metadata_session.close())
            self.cleanup_tasks.add(task)
            task.add_done_callback(consume_task)
        await finish_tasks(self.tasks | self.cleanup_tasks | subscription_tasks)

    async def room_name(self, room, fetch):
        real_room = self.room_aliases.get(room, room)
        name = self.room_names.get(room) or self.room_names.get(real_room)
        if fetch and not name and self.name_retry_at.get(real_room, 0) <= time():
            self.name_retry_at[real_room] = time() + 300
            try:
                if self.metadata_session is None:
                    self.metadata_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5))
                async with asyncio.timeout(5):
                    async with self.metadata_session.get(
                        'https://api.live.bilibili.com/room/v1/Room/get_info', params={'room_id': real_room},
                        headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://live.bilibili.com/'},
                    ) as response:
                        response.raise_for_status()
                        payload = await response.json()
                    if payload.get('code') != 0 or positive_id(payload['data'].get('uid')) is None:
                        raise ValueError('直播间信息暂不可用')
                    async with self.metadata_session.get(
                        'https://api.live.bilibili.com/live_user/v1/Master/info', params={'uid': payload['data']['uid']},
                        headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://live.bilibili.com/'},
                    ) as response:
                        response.raise_for_status()
                        payload = await response.json()
                    if payload.get('code') != 0:
                        raise ValueError('主播信息暂不可用')
                    name = payload['data']['info']['uname']
                    if isinstance(name, str) and name.strip():
                        name = ' '.join(name.split())[:80]
                        self.room_names[room] = self.room_names[real_room] = name
            except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
                logger.warning('[Jupiter] 房间 %s 的主播名暂未获取，可在管理面板填写通知名称', room)
        if self.stopping:
            raise asyncio.CancelledError
        return name if isinstance(name, str) and name else f'房间{room}'

    async def room_prefix(self, room, name=None):
        template = self.config.get('danmaku_prefix', DEFAULT_PREFIX)
        if name is None:
            name = await self.room_name(room, '{主播名}' in template)
        return substitute(template, {'主播名': name, '房间号': room})

    async def render_room_message(self, room, key, fields):
        template = configured_template(self.config, key)
        dependencies = set(TOKEN.findall(template))
        prefix = self.config.get('danmaku_prefix', DEFAULT_PREFIX)
        fetch_name = '主播名' in dependencies or ('前缀' in dependencies and '{主播名}' in prefix)
        name = await self.room_name(room, fetch_name)
        room_values = {'主播名': name, '房间号': room}
        now = time()
        return render(self.config, key, {
            **room_values, '前缀': await self.room_prefix(room, name),
            '房间链接': f'https://live.bilibili.com/{room}', '时间': event_time(now, now),
            **fields,
        })

    async def send_notification(self, target, text):
        if self.stopping or asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        if target != self.config.get('target_umo', '').strip():
            raise RuntimeError('推送目标已改变')
        if not isinstance(text, DiaryReport):
            return await self.context.send_message(target, MessageChain().message(text))

        # A single Nodes component is one forward on both QQ group and private sessions.
        platform = self.context.get_platform_inst(target.split(':', 1)[0])
        if platform is None:
            return False
        if not text.source.endswith('_text') and platform.meta().name == 'aiocqhttp':
            try:
                account = await asyncio.wait_for(platform.get_client().call_action('get_login_info'), 5)
                uin = positive_id(account.get('user_id'))
                if not uin:
                    raise ValueError('QQ 账号不可用')
                if not self.stopping and target == self.config.get('target_umo', '').strip():
                    return await self.context.send_message(target, text.chain(uin))
            except Exception as error:
                logger.warning('[Jupiter] 手帐合并转发失败（%s），改用分页文本', type(error).__name__)
        if self.stopping or target != self.config.get('target_umo', '').strip():
            raise RuntimeError('推送目标已改变')
        return await self.context.send_message(target, text.plain())

    async def announce_live(self, target, room, current):
        async with self.live_lock:
            room = self.room_aliases.get(room, room)
            key = (target, room)
            if self.live_states.get(key) is current:
                return
            key_name = 'live_start' if current else 'live_end'
            text = await self.render_room_message(room, key_name, {})
            sent = await self.send_notification(target, text)
            if not sent:
                raise RuntimeError('AstrBot 找不到绑定会话的适配器')
            self.live_states[key] = current

    def stop_client(self, client):
        if client in self.closed_clients:
            return
        self.closed_clients.add(client)
        client.remove_all_event_listener()
        # bilibili-api 17.4.2 has no public close method for a connecting or
        # failed LiveDanmaku. Its two task sets also outlive connect().
        for attribute in ('_LiveDanmaku__tasks', '_AsyncEvent__tasks'):
            tasks = list(getattr(client, attribute, ()))
            for task in tasks:
                if task is not asyncio.current_task():
                    task.cancel()
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)
                    task.add_done_callback(consume_task)
        owned = getattr(client, '_jupiter_transport', None)
        transport = getattr(client, '_LiveDanmaku__client', None)
        socket = getattr(client, '_LiveDanmaku__ws', None)
        if owned is not None or (transport is not None and socket is not None):
            # Only the Jupiter-owned aiohttp session is closed. Never close a
            # process-wide SDK session used by other Bilibili plugins.
            task = asyncio.create_task(owned.close() if owned is not None else transport.ws_close(socket))
            self.cleanup_tasks.add(task)
            task.add_done_callback(self.cleanup_tasks.discard)
            task.add_done_callback(consume_task)

    async def watch_room(self, room):
        credential = Credential(
            sessdata=self.config.get('bili_sessdata') or None,
            dedeuserid=self.config.get('bili_dedeuserid') or None,
            buvid3=self.config.get('bili_buvid3') or None,
        )
        async def notice(packet):
            if self.stopping:
                return
            real_room = positive_id(packet.get('room_real_id'))
            if real_room:
                self.room_aliases[room] = real_room
            kind = packet.get('type')
            if kind == 'VERIFICATION_SUCCESSFUL':
                self.status[room] = '已连接'
            elif isinstance(packet.get('data'), dict):
                self.handle_event(room, kind, packet['data'])

        delay = 5
        while not self.stopping:
            client = None
            try:
                client = create_danmaku(room, credential=credential, max_retry=0, retry_after=3)
                self.clients[room] = client
                client.add_event_listener('ALL', notice)
                self.status[room] = '连接中'
                await client.connect()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning('[Jupiter] 房间 %s 连接失败 (%s)', room, type(error).__name__)
            finally:
                if client is not None:
                    self.stop_client(client)
            if self.stopping:
                return
            if self.status[room] == '已连接':
                delay = 5
            self.status[room] = '断线，等待重连'
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)

    async def watch_bridge(self, url):
        token = self.config.get('bridge_token', '').strip()
        protocols = ('laplace-event-bridge-role-client', token) if token else ()
        if token:
            url = url.update_query(token=token)
        delay = 5
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            self.bridge_session = session
            while not self.stopping:
                self.status['Bridge'] = '连接中'
                try:
                    async with session.ws_connect(url, protocols=protocols, heartbeat=30) as ws:
                        self.status['Bridge'] = '已连接'
                        delay = 5
                        async for packet in ws:
                            if self.stopping:
                                return
                            if packet.type == aiohttp.WSMsgType.TEXT:
                                await self.read_bridge(ws, packet.data)
                except (aiohttp.ClientError, ValueError, TimeoutError) as error:
                    logger.warning('[Jupiter] Bridge 连接失败 (%s)', type(error).__name__)
                if self.stopping:
                    return
                self.status['Bridge'] = '断线，等待重连'
                await asyncio.sleep(delay)
                delay = min(delay * 2, 120)

    async def read_bridge(self, ws, payload):
        if payload == 'ping':
            await ws.send_str('pong')
            return
        try:
            events = json.loads(payload)
        except ValueError:
            return
        if isinstance(events, dict):
            if events.get('type') == 'ping':
                await ws.send_json({'type': 'pong', 'timestamp': int(time() * 1000), 'respondingTo': events.get('timestamp')})
                return
            events = [events]
        if isinstance(events, list):
            for event in events:
                if isinstance(event, dict):
                    self.handle_event(positive_id(event.get('origin')), event.get('type'), event)

    def handle_event(self, room, kind, raw):
        if self.stopping or room not in self.rooms or not isinstance(kind, str):
            return
        if kind in {'message', 'DANMU_MSG'}:
            self.received[room] = self.received.get(room, 0) + 1
        event = notification_event(kind, raw, self.rooms[room], self.config)
        if event and kind in {'message', 'DANMU_MSG'}:
            self.matched[room] = self.matched.get(room, 0) + 1
        target = self.config.get('target_umo', '').strip()
        if kind in ROOM_CHANGE_EVENTS:
            self.subscriptions.rule_monitor.room_changed(room, self.room_aliases.get(room, room))
        if target and event:
            try:
                self.outbox.put_nowait((target, room, *event))
            except asyncio.QueueFull:
                logger.warning('[Jupiter] 推送积压，跳过房间 %s 的一条通知', room)
        if target and self.event_rules:
            self.match_event_rules(target, room, kind, raw)

    def match_event_rules(self, target, room, kind, raw):
        event = notification_event(kind, raw, None, {
            'notify_room_entry': True, 'notify_stream': True, 'notify_superchat': True, 'gift_min_yuan': 0,
        })
        signal = live_signal(kind, raw, event)
        if not signal:
            return
        key, uid, name, body, price, stamp = signal
        now = monotonic()
        for rule in self.event_rules:
            if rule['event'] != key or (rule['target'] and rule['target'] != str(room)):
                continue
            if rule['scope'] == 'followed' and uid not in self.rooms[room]:
                continue
            if rule['scope'] == 'custom' and str(uid) not in rule['uids']:
                continue
            if price < rule['min_amount'] or rule['keyword'].casefold() not in body.casefold():
                continue
            identifier = rule['id']
            if now - self.rule_last_sent.get(identifier, -1e9) < rule['cooldown']:
                continue
            values = {'规则名': rule['name'], '对象': str(room), '房间号': str(room),
                      '链接': f'https://live.bilibili.com/{room}', '时间': stamp, '事件': EVENTS[key],
                      '用户名': name, 'UID': uid or '', '正文': body, '金额': f'{price:g}'}
            text = rule_message(rule, values, RULE_DEFAULTS['event'])
            try:
                self.outbox.put_nowait((target, room, 'rule', (identifier, text)))
            except asyncio.QueueFull:
                self.rule_status[identifier] = '推送队列已满'
            else:
                self.rule_last_sent[identifier] = now
                self.rule_status[identifier] = '已匹配，等待发送'

    async def deliver(self):
        while not self.stopping:
            target, room, key, fields = await self.outbox.get()
            if not self.stopping and target == self.config.get('target_umo', '').strip():
                try:
                    if key == 'rule':
                        identifier, text = fields
                        self.rule_status[identifier] = ('已发送' if await self.send_notification(target, text) else '发送失败')
                    elif key in {'live_start', 'live_end'}:
                        await self.announce_live(target, room, key == 'live_start')
                    else:
                        text = await self.render_room_message(room, key, fields)
                        if await self.send_notification(target, text):
                            self.sent[room] = self.sent.get(room, 0) + 1
                        else:
                            logger.warning('[Jupiter] AstrBot 找不到绑定会话的适配器')
                except Exception as error:
                    if key == 'rule':
                        self.rule_status[fields[0]] = '发送失败'
                    logger.warning('[Jupiter] QQ 通知发送失败 (%s)', type(error).__name__)
                await asyncio.sleep(1)

