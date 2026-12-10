import math
from time import time

from .activity_time import event_time
from .comments import mapping, number
from .monitor_rules import EVENTS


SIGNALS = {
    'LIKE_INFO_V3_CLICK': 'like', 'like-click': 'like',
    'GUARD_BUY': 'guard', 'USER_TOAST_MSG': 'guard', 'USER_TOAST_MSG_V2': 'guard', 'toast': 'guard',
    'ENTRY_EFFECT': 'entry_effect', 'ENTRY_EFFECT_MUST_RECEIVE': 'entry_effect', 'entry-effect': 'entry_effect',
    'ANCHOR_LOT_START': 'lottery_start', 'lottery-start': 'lottery_start',
    'ANCHOR_LOT_AWARD': 'lottery_result', 'lottery-result': 'lottery_result',
    'POPULARITY_RED_POCKET_START': 'red_start', 'POPULARITY_RED_POCKET_NEW': 'red_start',
    'red-envelope-start': 'red_start', 'POPULARITY_RED_POCKET_WINNER_LIST': 'red_result',
    'red-envelope-result': 'red_result',
    'RECALL_DANMU_MSG': 'recall', 'RECALL_DANMU': 'recall', 'message-recall': 'recall',
    'SUPER_CHAT_MESSAGE_DELETE': 'sc_delete', 'superchat-delete': 'sc_delete',
    'ROOM_SILENT_ON': 'mute', 'ROOM_SILENT_OFF': 'mute', 'room-mute-on': 'mute', 'room-mute-off': 'mute',
    'ROOM_BLOCK_MSG': 'user_block', 'user-block': 'user_block',
    'ROOM_ADMIN_ENTRANCE': 'mod', 'room_admin_entrance': 'mod', 'ROOM_ADMIN_REVOKE': 'mod',
    'mod-assign': 'mod', 'mod-revoke': 'mod',
    'WARNING': 'warning', 'CUT_OFF': 'warning', 'CUT_OFF_V2': 'warning',
    'live-warning': 'warning', 'live-cutoff': 'warning',
    'NOTICE_MSG': 'notice', 'COMMON_NOTICE_DANMAKU': 'notice', 'SYS_MSG': 'notice',
    'notice': 'notice', 'system': 'notice',
    'VOICE_JOIN_SWITCH': 'connection', 'VIDEO_CONNECTION_JOIN_START': 'connection',
    'VIDEO_CONNECTION_MSG': 'connection', 'VIDEO_CONNECTION_JOIN_END': 'connection',
    'WATCHED_CHANGE': 'watched', 'watched-update': 'watched',
    'LIKE_INFO_V3_UPDATE': 'likes_count', 'likes-update': 'likes_count',
    'ROOM_RANK': 'rank', 'ONLINE_RANK_V3': 'rank', 'ONLINE_RANK_TOP3': 'rank',
    'POPULAR_RANK_CHANGED': 'rank', 'HOT_RANK_CHANGED': 'rank', 'HOT_RANK_CHANGED_V2': 'rank',
    'AREA_RANK_CHANGED': 'rank', 'online-rank-update': 'rank',
}


def actor(data):
    member = mapping(data.get('user_info') or data.get('uinfo') or data.get('user'))
    base = mapping(member.get('base'))
    uid = number(data.get('uid') or member.get('uid') or data.get('mod'))
    name = data.get('uname') or data.get('username') or member.get('uname') or base.get('name')
    return uid, str(name or (uid if uid else ''))[:100]


def amount(value):
    if type(value) not in {int, float} or not 0 <= value <= 1_000_000_000 or not math.isfinite(value):
        return 0
    return value


def live_signal(kind, raw, parsed):
    direct = kind.isupper() or kind == 'room_admin_entrance'
    data = mapping(raw.get('data')) if direct else raw
    if kind == 'INTERACT_WORD_V2':
        data = mapping(data.get('pb_decoded'))
    uid, name = actor(data)
    stamp = data.get('timestampNormalized') or data.get('timestamp') or data.get('start_time')
    price = 0
    if parsed:
        key, fields = parsed
        uid = number(fields.get('UID')) or uid
        name = fields.get('用户名') or name
        body = fields.get('正文')
        if key == 'gift':
            price = amount(float(fields['金额']))
            body = f'{name} 赠送 {fields["礼物名"]} ×{fields["数量"]}'
        elif key == 'superchat':
            price = amount(data.get('price') if direct else data.get('priceNormalized'))
        if not body:
            body = f'{name} 进入直播间' if key == 'room_entry' else EVENTS[key]
        return key, uid, name, body, price, fields.get('时间') or event_time(stamp, time())

    key = SIGNALS.get(kind)
    if kind in {'interaction', 'INTERACT_WORD', 'INTERACT_WORD_V2'}:
        action = number(data.get('msg_type') if direct else data.get('action'))
        key = 'follow' if action in {2, 4, 5} else 'share' if action == 3 else None
    elif kind == 'SEND_GIFT' or kind == 'gift':
        key = 'gift'
        unit = data.get('coin_type') if direct else data.get('coinType')
        price = amount(data.get('total_coin')) / 1000 if direct and unit == 'gold' else (
            amount(data.get('priceNormalized')) if unit == 'gold' else 0)
    elif key == 'guard':
        price = amount(data.get('price')) / 1000 if direct else amount(data.get('priceNormalized'))
    if not key:
        return None

    body = next((text for field in ('message', 'msg', 'msg_common', 'text', 'rewardName', 'award_name',
                                   'toastName', 'gift_name', 'giftName')
                 if isinstance(text := data.get(field), str) and text.strip()), '')
    if key in {'watched', 'likes_count', 'rank'}:
        for field in ('watched', 'num', 'likes', 'click_count', 'rank'):
            value = data.get(field)
            if type(value) is int and value >= 0:
                body = f'{EVENTS[key]}：{value}'
                break
    elif key == 'gift':
        gift = data.get('giftName') or '礼物'
        count = data.get('num') if direct else data.get('giftAmount')
        body = f'{name} 赠送 {gift} ×{number(count) or 1}'.strip()
    elif key == 'mute':
        body = '开启房间禁言' if kind in {'ROOM_SILENT_ON', 'room-mute-on'} else '关闭房间禁言'
    elif key == 'mod' and not body:
        body = '任命房管' if kind in {'mod-assign', 'ROOM_ADMIN_ENTRANCE', 'room_admin_entrance'} else '撤销房管'
    return key, uid, name, (body or f'{name} {EVENTS[key]}'.strip())[:700], price, event_time(stamp, time())
