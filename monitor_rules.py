import asyncio
import hashlib
import json
import re
from time import monotonic, time

from bilibili_api import user

from .activity_time import event_time
from .comments import CommentMonitor, number
from .templates import substitute, validate_template


SNAPSHOTS = {
    'room': ('直播间资料', '房间号', 30, {
        'title': '标题', 'area': '分区', 'description': '简介', 'user_cover': '固定封面',
        'background': '背景', 'tags': '标签', 'live_status': '直播状态', 'attention': '房间关注数',
        'online': '人气值', 'pk_status': 'PK 状态',
    }, {'attention', 'online'}),
    'account': ('账号资料', 'B 站 UID', 120, {
        'name': '昵称', 'face': '头像', 'sign': '签名', 'follower': '粉丝数', 'following': '关注数',
    }, {'follower', 'following'}),
    'video': ('视频资料与数据', 'BV 号或 av 号', 120, {
        'title': '标题', 'desc': '简介', 'pic': '封面', 'pages': '分 P',
        'view': '播放数', 'danmaku': '弹幕数', 'reply': '评论数', 'favorite': '收藏数',
        'coin': '投币数', 'share': '分享数', 'like': '点赞数',
    }, {'view', 'danmaku', 'reply', 'favorite', 'coin', 'share', 'like'}),
}
EVENTS = {
    'danmaku': '弹幕', 'room_entry': '进房', 'live_start': '开播', 'live_end': '下播',
    'gift': '送礼', 'superchat': '醒目留言', 'like': '观众点赞', 'follow': '关注主播',
    'share': '分享房间', 'guard': '大航海', 'entry_effect': '进场特效',
    'lottery_start': '天选时刻开始', 'lottery_result': '天选时刻开奖',
    'red_start': '红包发放', 'red_result': '红包开奖', 'recall': '弹幕撤回',
    'sc_delete': '醒目留言删除', 'mute': '房间禁言状态', 'user_block': '观众禁言',
    'mod': '房管任免', 'warning': '平台警告或切断直播',
    'notice': '公开系统通知', 'connection': '连线或连麦',
    'watched': '看过人数更新', 'likes_count': '点赞总数更新', 'rank': '房间或高能榜变化',
}
ROOM_CHANGE_EVENTS = {'ROOM_CHANGE', 'room-name-update', 'CHANGE_ROOM_INFO', 'ROOM_SKIN_MSG'}
BASE_EXAMPLE = {'规则名': '嘉然直播间', '对象': '22637261', '链接': 'https://live.bilibili.com/22637261',
                '时间': '2026-12-10 20:15:06'}
CHANGE_EXAMPLE = {**BASE_EXAMPLE, '字段': '标题', '旧值': '今晚直播', '新值': '冬天吃什么', '变化量': ''}
EVENT_EXAMPLE = {**BASE_EXAMPLE, '事件': '弹幕', '房间号': '22637261', '用户名': '示例用户',
                 'UID': '12345', '正文': '你好！', '金额': '0'}
UPLOAD_EXAMPLE = {**BASE_EXAMPLE, '对象': '672328094', '作者': '嘉然今天吃什么', '标题': '新视频',
                  '链接': 'https://www.bilibili.com/video/BV1xx411c7mD', '发布时间': '2026-12-10 20:00:00'}
DEFAULTS = {
    'change': '【{规则名}】{字段}发生变化\n{旧值} → {新值}\n时间：{时间}',
    'event': '【{规则名}】{事件} · 房间 {房间号}\n{正文}\n时间：{时间}',
    'uploads': '【{规则名}】{作者}发布新视频\n{标题}\n{链接}',
}
ID_PATTERN = re.compile(r'[0-9]{1,20}\Z')
VIDEO_PATTERN = re.compile(r'(?:BV[a-zA-Z0-9]{10}|av[1-9][0-9]{0,19})\Z')


def rule_catalog():
    catalog = {}
    for kind, (label, target, minimum, fields, numeric) in SNAPSHOTS.items():
        catalog[kind] = dict(label=label, target=target, minimum=minimum, fields=fields,
                             numeric=sorted(numeric), example=CHANGE_EXAMPLE, default=DEFAULTS['change'])
    catalog['uploads'] = dict(label='独立视频投稿', target='B 站 UID', minimum=120,
                              example=UPLOAD_EXAMPLE, default=DEFAULTS['uploads'])
    catalog['event'] = dict(label='直播实时事件', target='房间号（可留空）', events=EVENTS,
                            example=EVENT_EXAMPLE, default=DEFAULTS['event'])
    return catalog


def normalized_rules(value, rooms):
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError('监测规则需要是一个列表，最多可配置 100 条')
    catalog = rule_catalog()
    room_ids = {str(room).partition(':')[0].strip() for room in rooms}
    result = []
    ids = set()
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise ValueError(f'规则 {index} 不是有效的对象')
        kind = item.get('kind')
        if not isinstance(kind, str) or kind not in catalog:
            raise ValueError(f'规则 {index} 的类型无效')
        spec = catalog[kind]
        identifier = item.get('id')
        if not isinstance(identifier, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', identifier) or identifier in ids:
            raise ValueError(f'规则 {index} 的 ID 无效或重复，请在管理面板重新添加')
        ids.add(identifier)
        name = item.get('name')
        enabled = item.get('enabled', True)
        target = item.get('target', '')
        if (not isinstance(name, str) or not 0 < len(name.strip()) <= 80
                or not isinstance(enabled, bool) or not isinstance(target, str)):
            raise ValueError(f'规则 {index} 需要填写有效的名称、状态和对象')
        target = target.strip()
        if kind == 'video':
            valid = bool(VIDEO_PATTERN.fullmatch(target))
        elif kind == 'event':
            valid = not target or (ID_PATTERN.fullmatch(target) and int(target) > 0)
            if valid and target and enabled and str(int(target)) not in room_ids:
                raise ValueError(f'规则「{name}」的房间需先加入监听直播间列表')
        else:
            valid = ID_PATTERN.fullmatch(target) and int(target) > 0
        if not valid:
            raise ValueError(f'规则「{name}」需要填写有效的{spec["target"]}')
        if target and kind != 'video':
            target = str(int(target))
        template = validate_template(item.get('template', ''), spec['example'], f'规则「{name}」')
        rule = dict(id=identifier, kind=kind, name=name.strip(), enabled=enabled, target=target, template=template)
        if kind == 'event':
            event = item.get('event')
            if not isinstance(event, str) or event not in EVENTS:
                raise ValueError(f'规则「{name}」需要选择直播事件')
            uids = item.get('uids', [])
            keyword = item.get('keyword', '')
            if not isinstance(uids, list) or len(uids) > 100 or any(
                not isinstance(uid, str) or not ID_PATTERN.fullmatch(uid) or not int(uid) for uid in uids
            ):
                raise ValueError(f'规则「{name}」的关注 UID 必须是正整数')
            if not isinstance(keyword, str) or len(keyword) > 200:
                raise ValueError(f'规则「{name}」的关键词最多 200 字')
            scope = item.get('scope', 'all')
            if scope not in ('all', 'followed', 'custom') or (scope == 'custom' and not uids):
                raise ValueError(f'规则「{name}」需要选择用户范围或填写 UID')
            rule.update(event=event, scope=scope, uids=list(dict.fromkeys(str(int(uid)) for uid in uids)),
                        keyword=keyword.strip(), min_amount=rule_int(item, 'min_amount', 0, 0, 1_000_000, name),
                        cooldown=rule_int(item, 'cooldown', 0, 0, 86400, name))
        else:
            minimum = spec['minimum']
            rule['interval'] = rule_int(item, 'interval', max(60, minimum), minimum, 86400, name)
            if kind in SNAPSHOTS:
                fields = item.get('fields', [])
                if not isinstance(fields, list) or not fields or any(
                    not isinstance(field, str) or field not in spec['fields'] for field in fields
                ):
                    raise ValueError(f'规则「{name}」至少选择一个可监测字段')
                rule.update(fields=list(dict.fromkeys(fields)), delta=rule_int(item, 'delta', 1, 1, 1_000_000_000, name))
        result.append(rule)
    return result


def rule_int(item, key, default, low, high, name):
    value = item.get(key, default)
    if type(value) is not int or not low <= value <= high:
        labels = {'interval': '检查间隔', 'delta': '最小变化量', 'min_amount': '最低金额', 'cooldown': '冷却时间'}
        raise ValueError(f'规则「{name}」的{labels[key]}需要是 {low}～{high} 之间的整数')
    return value


def rule_message(rule, fields, default):
    text = substitute(rule['template'] or default, fields)
    return text if text.strip() else substitute(default, fields)


class PublicAPIError(RuntimeError):
    def __init__(self, code):
        super().__init__(f'B 站接口返回 {code}')
        self.code = code


async def public_data(session, url, params):
    async with session.get(url, params=params, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://www.bilibili.com/'}) as response:
        response.raise_for_status()
        payload = await response.json()
    if not isinstance(payload, dict) or type(payload.get('code')) is not int:
        raise ValueError('B 站接口返回格式异常')
    if payload['code'] != 0:
        raise PublicAPIError(payload['code'])
    if not isinstance(payload.get('data'), dict):
        raise ValueError('B 站数据暂不可用')
    return payload['data']


async def fetch_snapshot(session, credential, rule):
    kind, target = rule['kind'], rule['target']
    if kind == 'room':
        data = await public_data(session, 'https://api.live.bilibili.com/room/v1/Room/get_info', {'room_id': target})
        values = dict(data)
        if 'area_name' in data:
            values['area'] = ' / '.join(str(data[key]) for key in ('parent_area_name', 'area_name') if data.get(key))
        if data.get('live_status') in {0, 1, 2}:
            values['live_status'] = {0: '未开播', 1: '直播中', 2: '轮播中'}[data['live_status']]
        else:
            values.pop('live_status', None)
        return values, f'https://live.bilibili.com/{target}'
    if kind == 'account':
        fields = rule['fields']
        account = user.User(int(target), credential=credential)
        values = {}
        if set(fields) & {'name', 'face', 'sign'}:
            values.update(await account.get_user_info())
        if set(fields) & {'following', 'follower'}:
            values.update(await account.get_relation_info())
        return values, f'https://space.bilibili.com/{target}'
    query = {'bvid': target} if target.startswith('BV') else {'aid': target[2:]}
    data = await public_data(session, 'https://api.bilibili.com/x/web-interface/view', query)
    values = {**data, **(data.get('stat') or {})}
    if isinstance(data.get('pages'), list):
        values['pages'] = ' / '.join(str(item.get('part') or '') for item in data['pages'] if isinstance(item, dict))
    return values, f'https://www.bilibili.com/video/{data.get("bvid") or target}'


async def fetch_uploads(credential, target):
    data = await user.User(int(target), credential=credential).get_videos(ps=10)
    uploads = (data.get('list') or {}).get('vlist')
    if not isinstance(uploads, list):
        raise ValueError('视频投稿列表返回格式异常')
    result = []
    for item in uploads:
        if not isinstance(item, dict):
            continue
        aid = number(item.get('aid'))
        if aid and number(item.get('mid')) in {0, int(target)}:
            result.append((aid, item))
    return sorted(result, key=lambda entry: (number(entry[1].get('created')), entry[0]))


class RuleMonitor:
    def __init__(self, config, send, state, save):
        self.config = config
        self.send = send
        self.state = state
        self.save = save
        self.rules = []
        self.status = {}
        self.next_due = {}
        self.last_started = {}
        self.failures = {}
        self.blocked_until = 0
        self.wakeup = asyncio.Event()

    def initialize(self, rules):
        self.rules = [rule for rule in rules if rule['enabled'] and rule['kind'] != 'event']
        self.next_due = {rule['id']: 0 for rule in self.rules}

    def room_changed(self, *rooms):
        now = monotonic()
        room_ids = {str(room) for room in rooms}
        for rule in self.rules:
            identifier = rule['id']
            if rule['kind'] == 'room' and rule['target'] in room_ids and not self.failures.get(identifier):
                due = max(now, self.blocked_until, self.last_started.get(identifier, 0) + 5)
                if due < self.next_due[identifier]:
                    self.next_due[identifier] = due
                    self.wakeup.set()

    async def poll(self, session, credential):
        while self.rules:
            target = self.config.get('target_umo', '').strip()
            rule = min(self.rules, key=lambda item: self.next_due[item['id']])
            identifier = rule['id']
            delay = max(0, self.next_due[identifier] - monotonic()) if target else 3
            if delay:
                self.wakeup.clear()
                try:
                    await asyncio.wait_for(self.wakeup.wait(), delay)
                except TimeoutError:
                    pass
                continue
            self.last_started[identifier] = monotonic()
            self.next_due[identifier] = monotonic() + rule['interval']
            try:
                async with asyncio.timeout(40):
                    await self.check(session, credential, target, rule)
            except Exception as error:
                code = getattr(error, 'status', None) or getattr(error, 'code', None)
                self.status[identifier] = f'检查失败（{type(error).__name__}{f" {code}" if code is not None else ""}）'
                failure = min(self.failures.get(identifier, 0) + 1, 5)
                self.failures[identifier] = failure
                retry = monotonic() + rule['interval'] + min(900, 30 * 2 ** (failure - 1))
                self.next_due[identifier] = retry
                if CommentMonitor.rate_limited(error):
                    self.blocked_until = monotonic() + 60
                    for key in self.next_due:
                        self.next_due[key] = max(self.next_due[key], self.blocked_until)
            else:
                self.status[identifier] = '检查成功'
                self.failures.pop(identifier, None)
            await asyncio.sleep(1)

    async def check(self, session, credential, target, rule):
        kind = rule['kind']
        key = hashlib.sha256(json.dumps(['rule', target, rule['id'], kind, rule['target']]).encode()).hexdigest()
        previous = self.state().get(key)
        now = time()
        fields = {'规则名': rule['name'], '对象': rule['target'], '时间': event_time(now, now)}
        if kind == 'uploads':
            uploads = await fetch_uploads(credential, rule['target'])
            if previous is None:
                self.save(key, [aid for aid, _ in uploads])
                return
            seen = list(previous)
            for aid, item in uploads:
                if aid in seen:
                    continue
                values = {**fields, '作者': item.get('author') or rule['target'], '标题': item.get('title') or f'av{aid}',
                          '链接': f'https://www.bilibili.com/video/{item.get("bvid") or f"av{aid}"}',
                          '发布时间': event_time(item.get('created'), now)}
                await self.send(target, rule_message(rule, values, DEFAULTS['uploads']))
                seen.append(aid)
                self.save(key, seen[-100:])
            return

        snapshot, link = await fetch_snapshot(session, credential, rule)
        labels, numeric = SNAPSHOTS[kind][3:]
        before = previous or {}
        current = dict(before)
        available = False
        for field in rule['fields']:
            new = snapshot.get(field)
            if field in numeric:
                if type(new) is not int or new < 0:
                    continue
            elif not isinstance(new, (str, int)):
                continue
            else:
                new = str(new)
            available = True
            if field not in before:
                current[field] = new
                continue
            old = before[field]
            difference = new - old if field in numeric else ''
            if new == old or (field in numeric and abs(difference) < rule['delta']):
                continue
            values = {**fields, '链接': link, '字段': labels[field], '旧值': str(old)[:600],
                      '新值': str(new)[:600], '变化量': difference}
            await self.send(target, rule_message(rule, values, DEFAULTS['change']))
            current[field] = new
            self.save(key, current)
        if not available:
            raise ValueError('接口未返回所选字段')
        if current != before:
            self.save(key, current)
